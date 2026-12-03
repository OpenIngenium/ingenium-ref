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

import os
from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import (
    get_input_output_paths, read_input_file, write_output_file,
    write_series_file, InputError, resolve_time_window, parse_telem_input,
    init_output_dict, aggregate_verification_status, abort_script,
    build_telem_series,
)
from ing_lib_openmct.openmct import (
    OpenMCTAPIClient, IngeniumOpenMCTError, parse_mcws_time, to_mcws_time,
)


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
    try:
        return parse_telem_input(channel_raw, 'id')
    except InputError as e:
        raise InputError(f'entry {entry_index}: {e}') from e


def _has_channel(entry_inputs):
    return entry_inputs.get('channel') not in (None, '')


def _has_evr(entry_inputs):
    return any(entry_inputs.get(f) not in (None, '') for f in EVR_FILTER_FIELDS)


def _evr_key(entry_inputs):
    """Dedup/lookup key for an EVR filter combination."""
    return (
        entry_inputs.get('datapath'),
        entry_inputs.get('evr_level'),
        entry_inputs.get('evr_name'),
        entry_inputs.get('evr_id'),
        entry_inputs.get('evr_message'),
    )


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

    Raises InputError when an entry has neither a channel nor any EVR filter.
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
        key = _evr_key(entry_inputs)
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
    output_dict = init_output_dict(
        input_dict,
        outputs={
            'start_time_date_time': '',
            'query_start': '',
            'query_end': '',
        },
        entry_outputs={'num_channel_samples': 0, 'num_evr_records': 0})
    entries = output_dict['entries']

    # Write initial output
    write_output_file(output_dict, output_file_abs_path)
    logger.info('Output file was initialized')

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
        abort_script(output_dict, output_file_abs_path, str(e))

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
        abort_script(output_dict, output_file_abs_path,
                     f'Failed to initialize OpenMCT client: {e}')

    # Fetch the open downlink sessions and confirm every entry's data path is
    # bound to one of them.
    try:
        client.get_downlink_sessions()
    except IngeniumOpenMCTError as e:
        abort_script(output_dict, output_file_abs_path,
                     f'Failed to list downlink sessions: {e}')

    available = sorted(client.downlink_sessions)
    bad = []
    for i, entry in enumerate(entries):
        data_path = (entry.get('entry_inputs') or {}).get('datapath')
        if data_path not in client.downlink_sessions:
            bad.append((i, data_path))

    if bad:
        msg = ('Invalid data path(s): '
               + ', '.join(f'entry {i}: {dp!r}' for i, dp in bad)
               + f". Available downlink data paths: {available or 'none'}")
        abort_script(output_dict, output_file_abs_path, msg)

    # Collect the channels and EVR filter sets to query.
    try:
        channel_requests = collect_channel_requests(entries)
        evr_requests = collect_evr_requests(entries)
    except InputError as e:
        abort_script(output_dict, output_file_abs_path, str(e))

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
            abort_script(output_dict, output_file_abs_path,
                         f"Channel history query failed for datapath '{datapath}': {e}")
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
            abort_script(output_dict, output_file_abs_path,
                         f"EVR history query failed for datapath '{req['datapath']}': {e}")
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
                evr_results.get(_evr_key(entry_inputs), []))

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

    # Build the series and write series.json; adapt the step's channel/EVR
    # requests to the generic telem/event contract of build_telem_series.
    telem_requests = [
        {'datapath': req['datapath'], 'telem_id': req['channel_id'],
         'dn_eu': req['dn_eu']}
        for req in channel_requests
    ]
    event_requests = [
        {'key': req['key'], 'event_name': req['evr_name']}
        for req in evr_requests
    ]
    series = build_telem_series(telem_requests, channel_rows_by_datapath,
                                event_requests, evr_results, time_domain)
    write_series_file(series, os.path.dirname(output_file_abs_path))

    # Report final custom_script_status
    custom_script_status = aggregate_verification_status(entries)
    output_dict['custom_script_status'] = custom_script_status
    write_output_file(output_dict, output_file_abs_path)
    logger.info(f'Custom script completed with status: {custom_script_status}')


if __name__ == '__main__':
    main()
