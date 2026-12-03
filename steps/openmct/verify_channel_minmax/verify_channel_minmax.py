"""
Ingenium custom script: verify_channel_minmax.py

This script verifies a telemetry channel's minimum or maximum value over a
time window via OpenMCT.

The query window is resolved from any two of start_time, end_time, and
timeout (script-level inputs); the script-level 'datapath' input routes the
query to a downlink session. Channel min/max samples are fetched once for
all entries through the /channels/minmax decimated query
(client.query_channel_minmax_dp), converted to channel objects via
channel_sample_to_telemetry, and each entry's min or max sample is
evaluated by ing_lib.steps.evaluate_verify_condition against its predict
(channel_id, dn_eu, verification condition; verify_on is VALUE only). Each
channel's evaluated value is also published to states.channel_variables
(keyed by channel_id) for downstream steps.

"""

from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import (
    get_input_output_paths, read_input_file, write_output_file,
    init_output_dict, aggregate_verification_status, abort_script,
    resolve_time_window, parse_telem_input, check_telemetry_query,
    evaluate_verify_condition, confirm_numeric, InputError,
)
from ing_lib_openmct.openmct import (
    OpenMCTAPIClient, IngeniumOpenMCTError, build_query_dict,
    channel_sample_to_telemetry, VALUE_TYPE_BY_DN_EU,
)

# ChannelSample fields copied verbatim from telem_details into entry_outputs
TELEM_DETAIL_FIELDS = (
    'dn', 'eu', 'ert', 'scet', 'sclk', 'lst', 'record_type',
    'dn_alarm_state', 'eu_alarm_state', 'module', 'realtime', 'dss_id',
    'is_stale',
)

# All per-entry output fields declared in custom_script.xml
ENTRY_OUTPUT_FIELDS = (
    'measured_value', 'actual_value', 'telem_time', 'channel_id',
) + TELEM_DETAIL_FIELDS

VALID_MIN_MAX = ('MIN', 'MAX')

# Decimation bucket count for the minmax query (the API requires > 1). Only
# bucket extremes are returned, so the smallest valid size preserves the
# window-wide min/max while transferring the fewest rows.
MINMAX_QUERY_SIZE = 2


def resolve_channel_id(entry_inputs):
    """
    Return the MCWS channel_id for an entry: the 'channel_id' input when set,
    otherwise the id component of the 'channel_name' FLIGHT_TELEM input
    ('channel_id,channel_name').
    """
    channel_id = entry_inputs.get('channel_id')
    if channel_id not in (None, ''):
        return channel_id
    return parse_telem_input(entry_inputs.get('channel_name'), 'id')


def build_query(entries):
    """
    Build the predict list for evaluate_verify_condition from every entry's
    entry_inputs, with verify_wait 'VERIFY' injected into each predict.
    Validates each entry's min_max value and the assembled query.
    """
    query = []
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        try:
            channel_id = resolve_channel_id(entry_inputs)
            min_max = entry_inputs.get('min_max')
            if min_max not in VALID_MIN_MAX:
                raise InputError(
                    f"invalid min_max {min_max!r}: expected one of {VALID_MIN_MAX}")
            normalized = dict(entry_inputs, telem_name=channel_id,
                              verify_wait='VERIFY')
            query.append(build_query_dict(normalized))
        except InputError as e:
            raise InputError(f'entry {i}: {e}') from e
    check_telemetry_query(query)
    return query


def select_minmax_sample(samples, dn_eu, min_max):
    """
    Return the sample holding the minimum or maximum value among a channel's
    minmax query rows. Every returned row is a decimation-bucket extreme, so
    the numeric extreme over all of them is the window-wide min/max; the
    eu_or_dn flag is not needed. Rows whose dn (raw_value) or eu (eng_value)
    is non-numeric are skipped; returns None when none are eligible.
    """
    value_key = VALUE_TYPE_BY_DN_EU.get(dn_eu)
    best = None
    for sample in samples:
        value = sample.get(value_key)
        if not confirm_numeric(value):
            continue
        if best is None:
            best = sample
            continue
        best_value = float(best.get(value_key))
        if (min_max == 'MIN' and float(value) < best_value) or \
                (min_max == 'MAX' and float(value) > best_value):
            best = sample
    return best


def apply_telem_result_to_entry(entry, telem_result):
    """
    Populate an entry's verification_status/entry_outputs from the predict
    result returned by evaluate_verify_condition for that entry.

    ``measured_value`` is sourced from the raw sample (telem_details), the
    value as reported before any bit mask or prior value evaluation is
    applied to produce ``actual_value``.
    """
    telem_details = telem_result.get('telem_details') or {}
    value_type = VALUE_TYPE_BY_DN_EU.get(
        (entry.get('entry_inputs') or {}).get('dn_eu'))
    outputs = entry['entry_outputs']

    entry['verification_status'] = telem_result.get('verification_status')
    outputs['measured_value'] = telem_details.get(value_type, '')
    actual_value = telem_result.get('actual_value')
    outputs['actual_value'] = actual_value if actual_value is not None else ''
    outputs['telem_time'] = telem_details.get('time') or ''
    outputs['channel_id'] = (telem_details.get('channel_id')
                             or telem_result.get('telem_uuid') or '')
    for field in TELEM_DETAIL_FIELDS:
        value = telem_details.get(field)
        outputs[field] = value if value is not None else ''


def update_channel_variables(output_dict, query, results):
    """
    Publish each queried channel's evaluated actual value into the output's
    states.channel_variables map keyed by channel_id so downstream steps can
    evaluate CHANGE conditions against them. Channels without a value (e.g.
    no eligible samples) are skipped.
    """
    channel_variables = output_dict['states']['channel_variables']
    for predict, result in zip(query, results):
        if result is None:
            continue
        actual_value = result.get('actual_value')
        if actual_value in (None, ''):
            continue
        channel_variables[predict['telem_uuid']] = actual_value


def main():

    # Load custom script input/output paths
    error_msg = 'USAGE: ./verify_channel_minmax.py input_file_path output_file_path'
    input_file_abs_path, output_file_abs_path = get_input_output_paths(error_msg)

    logger.info(f'input_file_abs_path: {input_file_abs_path}')
    logger.info(f'output_file_abs_path: {output_file_abs_path}')

    # Read the input file
    logger.info('Reading custom script inputs')
    input_dict = read_input_file(input_file_abs_path)

    # Initialize output data
    output_dict = init_output_dict(
        input_dict,
        entry_outputs={field: '' for field in ENTRY_OUTPUT_FIELDS})
    entries = output_dict['entries']

    # Write initial output
    write_output_file(output_dict, output_file_abs_path)
    logger.info('Output file was initialized')

    # Create OpenMCT API client; reads OPENMCT_URL etc. from the environment.
    try:
        client = OpenMCTAPIClient()
    except Exception as e:
        logger.debug('OpenMCT client initialization exception details', exc_info=True)
        abort_script(output_dict, output_file_abs_path,
                     f'Failed to initialize OpenMCT client: {e}')

    # Fetch the open downlink sessions and confirm the data path this step was
    # given is bound to one of them.
    try:
        client.get_downlink_sessions()
    except IngeniumOpenMCTError as e:
        for entry in entries:
            entry['verification_status'] = 'ERROR'
        abort_script(output_dict, output_file_abs_path,
                     f'Failed to list downlink sessions: {e}')

    script_inputs = input_dict.get('inputs') or {}
    data_path = script_inputs.get('datapath')
    available = sorted(client.downlink_sessions)
    if data_path not in client.downlink_sessions:
        abort_script(
            output_dict, output_file_abs_path,
            f"Data path {data_path!r} is not bound to any open downlink "
            f"session. Available downlink data paths: {available or 'none'}")

    logger.info(f"Data path {data_path!r} is bound to downlink session "
                f"{client.downlink_sessions[data_path]}")

    # Resolve the query window from exactly two of start_time/end_time/
    # timeout and build the predict list (one per entry).
    try:
        query_start, query_end = resolve_time_window(
            start_time=script_inputs.get('start_time'),
            end_time=script_inputs.get('end_time'),
            timeout=script_inputs.get('timeout'))
        query = build_query(entries)
    except (InputError, ValueError) as e:
        logger.error(f'Failed to build telemetry query: {e}')
        for entry in entries:
            entry['verification_status'] = 'ERROR'
        abort_script(output_dict, output_file_abs_path,
                     f'Telemetry query construction failed: {e}')

    logger.info('Querying channel min/max: channels=%s window=%s to %s',
                len(entries), query_start, query_end)

    if entries:
        channel_ids = sorted({predict['telem_uuid'] for predict in query})
        try:
            rows = client.query_channel_minmax_dp(
                data_path, channel_ids=channel_ids,
                size=MINMAX_QUERY_SIZE,
                start_time=query_start, end_time=query_end)
        except IngeniumOpenMCTError as e:
            logger.error(f'Channel min/max query failed: {e}')
            for entry in entries:
                entry['verification_status'] = 'ERROR'
            abort_script(output_dict, output_file_abs_path,
                         f'Channel min/max query failed: {e}')

        samples_by_channel = {}
        for row in rows:
            channel_id = row.get('channel_id')
            if channel_id in channel_ids:
                samples_by_channel.setdefault(channel_id, []).append(
                    channel_sample_to_telemetry(row))

        output_summary = ''
        results = []
        for i, entry in enumerate(entries):
            entry_inputs = entry.get('entry_inputs') or {}
            predict = query[i]
            sample = select_minmax_sample(
                samples_by_channel.get(predict['telem_uuid'], []),
                predict['dn_eu'], entry_inputs.get('min_max'))
            # The window is fully resolved, so absent or ineligible samples
            # evaluate immediately (FAIL, or PASS for NOT_PRESENT).
            telem_result = evaluate_verify_condition(
                [sample] if sample is not None else [], predict,
                query_timeout=True)
            results.append(telem_result)
            apply_telem_result_to_entry(entry, telem_result)
            output_summary += (
                f"Queried Channel {predict['telem_uuid']} "
                f"{entry_inputs.get('min_max')} ({predict['dn_eu']}) "
                f"with status of {entry.get('verification_status')}\n")

        update_channel_variables(output_dict, query, results)
        output_dict['output_summary'] = output_summary
        write_output_file(output_dict, output_file_abs_path)

    # Report final custom_script_status
    custom_script_status = aggregate_verification_status(entries)
    output_dict['custom_script_status'] = custom_script_status
    write_output_file(output_dict, output_file_abs_path)
    final_log = {
        'PASS': logger.info,
        'FAIL': logger.warning,
    }.get(custom_script_status, logger.error)
    final_log('Custom script completed with status: %s', custom_script_status)


if __name__ == '__main__':
    main()
