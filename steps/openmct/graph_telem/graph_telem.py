"""
Ingenium custom script: graph_telem.py

This script graphs telemetry channels and/or EVRs over a time window via
OpenMCT.

The query window is resolved from any two of start_time, end_time, and
timeout (timeout is a seconds offset from whichever endpoint is given).
Channel samples are queried once per datapath and EVR records once per
unique entry filter set via the OpenMCT adaptation library. Results are
emitted as the telem_series series - HORIZONTAL series keyed by channel id,
VERTICAL series keyed by EVR name - plus per-entry sample/record counts.
"""

import sys
import os
import copy
from datetime import datetime, timedelta, timezone
from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import (
    get_input_output_paths, read_input_file, write_output_file,
    write_series_file, InputError,
)

# resolve_time_window belongs to ingenium-lib (ing_lib/steps.py); until the
# published version exports it, fall back to a local copy implementing the
# identical contract: exactly two of start_time/end_time/timeout, DOY-only
# start/end times, timeout as a seconds offset, InputError on bad inputs.
# TODO(openmct): drop the fallback once ingenium-lib exports resolve_time_window
try:
    from ing_lib.steps import resolve_time_window
except ImportError:

    def resolve_time_window(start_time=None, end_time=None, timeout=None):
        """
        Resolve a (start, end) UTC datetime pair from exactly two of
        start_time / end_time / timeout.

        - Exactly two of the three must be provided; fewer or more raise
          InputError naming what was given.
        - start_time/end_time are DOY strings ('YYYY-DDDTHH:MM:SS[.fff]');
          naive values are treated as UTC.
        - timeout is an int seconds offset: start_time + timeout -> end_time,
          or end_time - timeout -> start_time.
        - start < end is required.

        Returns (query_start, query_end) as timezone-aware UTC datetimes.
        """
        given = [name for name, value in
                 (('start_time', start_time), ('end_time', end_time), ('timeout', timeout))
                 if value is not None]
        if len(given) != 2:
            raise InputError(
                'Exactly two of start_time, end_time, and timeout must be '
                f'provided; got {given or "none"}'
            )

        def _parse_doy(name, value):
            for fmt in ('%Y-%jT%H:%M:%S.%f', '%Y-%jT%H:%M:%S'):
                try:
                    return datetime.strptime(str(value), fmt).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
            raise InputError(
                f"Unable to parse {name} '{value}': expected DOY format "
                "'YYYY-DDDTHH:MM:SS[.fff]'"
            )

        start = _parse_doy('start_time', start_time) if start_time is not None else None
        end = _parse_doy('end_time', end_time) if end_time is not None else None

        if timeout is not None:
            try:
                offset = timedelta(seconds=int(timeout))
            except (TypeError, ValueError) as e:
                raise InputError(f"Unable to parse timeout '{timeout}': {e}") from e
            if start is not None:
                end = start + offset
            else:
                start = end - offset

        if end <= start:
            raise InputError(
                f'Invalid time window: end ({to_mcws_time(end)}) must be after '
                f'start ({to_mcws_time(start)})'
            )
        return start, end

# Guard the adaptation import so the script reports a clean ERROR instead of
# crashing at import time when ingenium-lib-openmct is not installed.
try:
    from ing_lib_openmct.openmct import (
        OpenMCTAPIClient, IngeniumOpenMCTError, parse_mcws_time, to_mcws_time,
    )
except ImportError:
    OpenMCTAPIClient = None
    IngeniumOpenMCTError = Exception

    def parse_mcws_time(value):
        """Minimal fallback for ing_lib_openmct.openmct.parse_mcws_time."""
        if isinstance(value, datetime):
            parsed = value
        else:
            parsed = None
            for fmt in ('%Y-%jT%H:%M:%S.%f', '%Y-%jT%H:%M:%S'):
                try:
                    parsed = datetime.strptime(str(value), fmt)
                    break
                except ValueError:
                    continue
            if parsed is None:
                parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def to_mcws_time(value):
        """Minimal fallback for ing_lib_openmct.openmct.to_mcws_time."""
        if isinstance(value, str):
            return value
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        return value.strftime('%Y-%jT%H:%M:%S.') + f"{value.microsecond // 1000:03d}"


# matplotlib tab10 palette (hex; no matplotlib dependency)
SERIES_COLOR_PALETTE = [
    '#1f77b4', '#ff7f0e', '#2ca02c', '#d62728', '#9467bd',
    '#8c564b', '#e377c2', '#7f7f7f', '#bcbd22', '#17becf',
]

VALID_TIME_DOMAINS = ('ERT', 'SCET', 'SCLK')

EVR_FILTER_FIELDS = ('evr_level', 'evr_name', 'evr_id', 'evr_message')


def parse_time_domain(time_domain_raw):
    """Validate the time_domain input; defaults to 'ERT'."""
    time_domain = str(time_domain_raw or 'ERT').upper()
    if time_domain not in VALID_TIME_DOMAINS:
        raise InputError(
            f"Invalid time_domain {time_domain_raw!r}: expected one of {VALID_TIME_DOMAINS}"
        )
    return time_domain


def parse_channel_id(channel_raw, entry_index):
    """Extract the channel id from the 'channel_id,channel_name' input."""
    if not isinstance(channel_raw, str) or not channel_raw.split(',', 1)[0].strip():
        raise InputError(
            f"entry {entry_index}: invalid channel {channel_raw!r}: "
            "expected 'channel_id,channel_name'"
        )
    return channel_raw.split(',', 1)[0].strip()


def parse_evr_name(evr_name_raw, entry_index):
    """Extract the EVR name from an 'evr_id,evr_name' (or bare name) input."""
    if not isinstance(evr_name_raw, str) or not evr_name_raw.split(',', 1)[-1].strip():
        raise InputError(
            f"entry {entry_index}: invalid evr_name {evr_name_raw!r}: "
            "expected 'evr_id,evr_name' or an EVR name"
        )
    return evr_name_raw.split(',', 1)[-1].strip()


def _has_channel(entry_inputs):
    return entry_inputs.get('channel') not in (None, '')


def _has_evr(entry_inputs):
    return any(entry_inputs.get(f) not in (None, '') for f in EVR_FILTER_FIELDS)


def _evr_key(entry_inputs, evr_name):
    """Dedup/lookup key for an EVR filter combination."""
    return (
        entry_inputs.get('datapath'),
        entry_inputs.get('evr_level'),
        evr_name,
        entry_inputs.get('evr_id'),
        entry_inputs.get('evr_message'),
    )


def evr_key_for_entry(entry_inputs, entry_index):
    """The EVR filter-combination key for an entry's entry_inputs."""
    evr_name = None
    if entry_inputs.get('evr_name') not in (None, ''):
        evr_name = parse_evr_name(entry_inputs['evr_name'], entry_index)
    return _evr_key(entry_inputs, evr_name)


def collect_channel_requests(entries):
    """
    Ordered, deduplicated channel requests from every entry's entry_inputs:
    {datapath, channel_id, dn_eu}. dn_eu defaults to 'EU' per the step
    definition and selects the dn/eu column at series-build time.

    Raises InputError on malformed channel or dn_eu inputs.
    """
    requests = []
    seen = set()
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        if not _has_channel(entry_inputs):
            continue
        channel_id = parse_channel_id(entry_inputs['channel'], i)
        dn_eu = str(entry_inputs.get('dn_eu') or 'EU').upper()
        if dn_eu not in ('DN', 'EU'):
            raise InputError(
                f"entry {i}: invalid dn_eu {entry_inputs.get('dn_eu')!r}: "
                "expected 'DN' or 'EU'"
            )
        key = (entry_inputs.get('datapath'), channel_id, dn_eu)
        if key not in seen:
            seen.add(key)
            requests.append({
                'datapath': entry_inputs.get('datapath'),
                'channel_id': channel_id,
                'dn_eu': dn_eu,
            })
    return requests


def collect_evr_requests(entries):
    """
    Ordered, deduplicated EVR filter requests from every entry's
    entry_inputs: {datapath, evr_level, evr_name, evr_id, evr_message, key}.

    Raises InputError when an entry has neither a channel nor any EVR filter,
    or on a malformed evr_name.
    """
    requests = []
    seen = set()
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        if not _has_evr(entry_inputs):
            if not _has_channel(entry_inputs):
                raise InputError(
                    f'entry {i}: nothing to graph; provide a channel and/or '
                    'EVR filters'
                )
            continue
        key = evr_key_for_entry(entry_inputs, i)
        if key not in seen:
            seen.add(key)
            requests.append({
                'datapath': entry_inputs.get('datapath'),
                'evr_level': entry_inputs.get('evr_level'),
                'evr_name': key[2],
                'evr_id': entry_inputs.get('evr_id'),
                'evr_message': entry_inputs.get('evr_message'),
                'key': key,
            })
    return requests


def _series_x_value(row, time_col):
    """The series x value for a row: DOY string for ert/scet, numeric sclk."""
    raw = row.get(time_col)
    if raw in (None, ''):
        return None
    if time_col == 'sclk':
        # SCLK is a spacecraft clock, not a parseable UTC time; graph the
        # numeric value so points order sensibly
        try:
            return float(raw)
        except (TypeError, ValueError):
            return raw
    return to_mcws_time(parse_mcws_time(raw))


def _series_value(raw):
    """Numeric channel values when possible; pass strings through."""
    try:
        return float(raw)
    except (TypeError, ValueError):
        return raw


def build_telem_series(channel_requests, channel_rows_by_datapath,
                       evr_requests, evr_results, time_domain):
    """
    Build the telem_series series structure:

        {'telem_series': {'timetype': <time_domain>, 'series': [...]}}

    One HORIZONTAL series per requested (channel_id, dn_eu), named by
    channel id ('<id> (DN)'/'<id> (EU)' only when the same id is graphed both
    ways). One VERTICAL series per unique EVR name, labelled by each
    record's message.
    """
    time_col = time_domain.lower()
    series_list = []

    dn_eus_by_channel = {}
    for req in channel_requests:
        dn_eus_by_channel.setdefault(req['channel_id'], set()).add(req['dn_eu'])

    seen_channel_series = set()
    for req in channel_requests:
        key = (req['channel_id'], req['dn_eu'])
        if key in seen_channel_series:
            continue
        seen_channel_series.add(key)
        name = req['channel_id']
        if len(dn_eus_by_channel[name]) > 1:
            name = f"{name} ({req['dn_eu']})"
        value_col = 'dn' if req['dn_eu'] == 'DN' else 'eu'
        data = []
        for row in channel_rows_by_datapath.get(req['datapath'], []):
            if row.get('channel_id') != req['channel_id']:
                continue
            x = _series_x_value(row, time_col)
            if x is None:
                continue
            data.append((x, _series_value(row.get(value_col))))
        data.sort(key=lambda point: point[0])
        series_list.append({'name': name, 'series_type': 'HORIZONTAL', 'data': data})

    evr_points_by_name = {}
    for req in evr_requests:
        for row in evr_results.get(req['key'], []):
            name = req['evr_name'] or row.get('name') or row.get('evr_name') or 'UNKNOWN'
            x = _series_x_value(row, time_col)
            if x is None:
                continue
            evr_points_by_name.setdefault(name, set()).add(
                (x, row.get('message') or name))

    for name, points in evr_points_by_name.items():
        series_list.append({
            'name': name,
            'series_type': 'VERTICAL',
            'data': sorted(points, key=lambda point: point[0]),
        })

    for i, series in enumerate(series_list):
        series['color'] = SERIES_COLOR_PALETTE[i % len(SERIES_COLOR_PALETTE)]

    return {'telem_series': {'timetype': time_domain, 'series': series_list}}


def _abort(output_dict, output_file_abs_path, entries, msg, entry_indexes=None):
    """Log msg, flag entries ERROR, persist the output, and exit."""
    logger.error(msg)
    targets = entries if entry_indexes is None else [entries[i] for i in entry_indexes]
    for entry in targets:
        entry['verification_status'] = 'ERROR'
    output_dict['output_summary'] = msg
    output_dict['custom_script_status'] = 'ERROR'
    write_output_file(output_dict, output_file_abs_path)
    sys.exit(-1)


def main():

    # Load custom script input/output paths
    error_msg = 'USAGE: ./graph_telem.py input_file_path output_file_path'
    input_file_abs_path, output_file_abs_path = get_input_output_paths(error_msg)

    logger.info(f'input_file_abs_path: {input_file_abs_path}')
    logger.info(f'output_file_abs_path: {output_file_abs_path}')

    # Read the input file
    logger.info('Reading custom script inputs')
    input_dict = read_input_file(input_file_abs_path)

    # Initialize output data
    entries = copy.deepcopy(input_dict.get('entries', []))
    for entry in entries:
        entry['verification_status'] = 'PENDING'
        entry['entry_outputs'] = {'num_channel_samples': 0, 'num_evr_records': 0}

    output_dict = {
        'custom_script_status': 'PENDING',
        'outputs': {
            'start_time_date_time': '',
            'query_start': '',
            'query_end': '',
        },
        'entries': entries
    }

    # Write initial output
    write_output_file(output_dict, output_file_abs_path)
    logger.info('Output file was initialized')

    if OpenMCTAPIClient is None:
        _abort(output_dict, output_file_abs_path, entries,
               'ingenium-lib-openmct is not installed; this step cannot execute')

    # Resolve the query window: exactly two of start_time/end_time/timeout,
    # plus the time domain to graph against.
    script_inputs = input_dict.get('inputs', {})
    try:
        query_start, query_end = resolve_time_window(
            start_time=script_inputs.get('start_time'),
            end_time=script_inputs.get('end_time'),
            timeout=script_inputs.get('timeout'))
        time_domain = parse_time_domain(script_inputs.get('time_domain'))
    except InputError as e:
        _abort(output_dict, output_file_abs_path, entries, str(e))

    outputs = output_dict['outputs']
    outputs['query_start'] = to_mcws_time(query_start)
    outputs['query_end'] = to_mcws_time(query_end)
    outputs['start_time_date_time'] = (
        to_mcws_time(parse_mcws_time(script_inputs['start_time']))
        if script_inputs.get('start_time') not in (None, '')
        else to_mcws_time(query_start)
    )
    write_output_file(output_dict, output_file_abs_path)

    # Create OpenMCT API client; reads OPENMCT_URL etc. from the environment.
    try:
        client = OpenMCTAPIClient()
    except Exception as e:
        logger.debug('OpenMCT client initialization exception details', exc_info=True)
        _abort(output_dict, output_file_abs_path, entries,
               f'Failed to initialize OpenMCT client: {e}')

    # Fetch the open downlink sessions and confirm every entry's data path is
    # bound to one of them.
    try:
        client.get_downlink_sessions()
    except IngeniumOpenMCTError as e:
        _abort(output_dict, output_file_abs_path, entries,
               f'Failed to list downlink sessions: {e}')

    available = sorted(client.downlink_sessions)
    bad = []
    for i, entry in enumerate(entries):
        data_path = (entry.get('entry_inputs') or {}).get('datapath')
        if data_path not in client.downlink_sessions:
            bad.append((i, data_path))
            entry['verification_status'] = 'ERROR'

    if bad:
        msg = ('Invalid data path(s): '
               + ', '.join(f'entry {i}: {dp!r}' for i, dp in bad)
               + f". Available downlink data paths: {available or 'none'}")
        _abort(output_dict, output_file_abs_path, entries, msg, [i for i, _ in bad])

    # Collect the channels and EVR filter sets to query.
    try:
        channel_requests = collect_channel_requests(entries)
        evr_requests = collect_evr_requests(entries)
    except InputError as e:
        _abort(output_dict, output_file_abs_path, entries, str(e))

    # SCLK cannot bound an MCWS query (only 'ert'/'scet' are valid query
    # domains); keep ERT window bounds and use the rows' sclk column as the
    # graph x-axis when SCLK is selected.
    query_time_domain = 'scet' if time_domain == 'SCET' else 'ert'

    # Query every requested channel once per datapath.
    channel_rows_by_datapath = {}
    channels_by_datapath = {}
    for req in channel_requests:
        channels_by_datapath.setdefault(req['datapath'], set()).add(req['channel_id'])

    for datapath, channel_ids in channels_by_datapath.items():
        logger.info(f'Querying {len(channel_ids)} channel(s) on datapath {datapath!r}')
        try:
            channel_rows_by_datapath[datapath] = client.query_channels_dp(
                datapath, channel_ids=sorted(channel_ids),
                start_time=query_start, end_time=query_end,
                time_domain=query_time_domain)
        except IngeniumOpenMCTError as e:
            _abort(output_dict, output_file_abs_path, entries,
                   f"Channel history query failed for datapath '{datapath}': {e}",
                   [i for i, entry in enumerate(entries)
                    if (entry.get('entry_inputs') or {}).get('datapath') == datapath])
        write_output_file(output_dict, output_file_abs_path)

    # Query EVR records once per unique filter combination.
    evr_results = {}
    for req in evr_requests:
        logger.info(f'Querying EVRs on datapath {req["datapath"]!r}: {req}')
        try:
            rows = client.query_evrs_dp(
                req['datapath'], names=req['evr_name'], levels=req['evr_level'],
                start_time=query_start, end_time=query_end,
                time_domain=query_time_domain)
        except IngeniumOpenMCTError as e:
            _abort(output_dict, output_file_abs_path, entries,
                   f"EVR history query failed for datapath '{req['datapath']}': {e}",
                   [i for i, entry in enumerate(entries)
                    if _has_evr(entry.get('entry_inputs') or {})
                    and evr_key_for_entry(entry.get('entry_inputs') or {}, i) == req['key']])
        # evr_id and evr_message are applied client-side: MCWS filter terms
        # are exact-match columns, and message matching is a substring test.
        if req['evr_id'] not in (None, ''):
            rows = [r for r in rows if str(r.get('event_id', '')) == str(req['evr_id'])]
        if req['evr_message'] not in (None, ''):
            rows = [r for r in rows
                    if str(req['evr_message']) in (r.get('message') or '')]
        evr_results[req['key']] = rows
        write_output_file(output_dict, output_file_abs_path)

    # Per-entry outputs and summary
    total_channel_samples = 0
    total_evr_records = 0
    summary_lines = []
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        datapath = entry_inputs.get('datapath')

        num_channel_samples = 0
        if _has_channel(entry_inputs):
            channel_id = parse_channel_id(entry_inputs['channel'], i)
            num_channel_samples = sum(
                1 for row in channel_rows_by_datapath.get(datapath, [])
                if row.get('channel_id') == channel_id)

        num_evr_records = 0
        if _has_evr(entry_inputs):
            num_evr_records = len(
                evr_results.get(evr_key_for_entry(entry_inputs, i), []))

        entry['entry_outputs']['num_channel_samples'] = num_channel_samples
        entry['entry_outputs']['num_evr_records'] = num_evr_records
        entry['verification_status'] = 'PASS'

        total_channel_samples += num_channel_samples
        total_evr_records += num_evr_records
        summary_lines.append(
            f'entry {i}: {num_channel_samples} channel sample(s), '
            f'{num_evr_records} EVR record(s)')

    num_channels = len({req['channel_id'] for req in channel_requests})
    output_dict['output_summary'] = (
        f'Graphed {total_channel_samples} channel sample(s) across '
        f'{num_channels} channel(s) and {total_evr_records} EVR record(s) '
        f'from {outputs["query_start"]} to {outputs["query_end"]} '
        f'({time_domain})\n' + '\n'.join(summary_lines))

    # Build the series and write series.json
    series = build_telem_series(channel_requests, channel_rows_by_datapath,
                                evr_requests, evr_results, time_domain)
    write_series_file(series, os.path.dirname(output_file_abs_path))

    # Report final custom_script_status
    statuses = [entry['verification_status'] for entry in entries]
    custom_script_status = 'ERROR' if 'ERROR' in statuses else 'PASS'
    output_dict['custom_script_status'] = custom_script_status
    write_output_file(output_dict, output_file_abs_path)
    logger.info(f'Custom script completed with status: {custom_script_status}')


if __name__ == '__main__':
    main()
