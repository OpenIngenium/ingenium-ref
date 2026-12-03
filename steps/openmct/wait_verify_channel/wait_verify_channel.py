"""
Ingenium custom script: wait_verify_channel.py

This script waits for and/or verifies telemetry channel values via OpenMCT.

Each entry produces one predict (channel_id, dn_eu, verification condition,
and an optional prior_value when verify_on is CHANGE) evaluated by
ing_lib.steps.verify_wait_telemetry against channel history polled through
the downlink session bound to the script-level 'datapath' input. Per-poll
snapshots are applied to the entries as they arrive so the output file
reflects live progress; each channel's latest value is also published to
states.channel_variables (keyed by channel_id) for downstream CHANGE checks.

"""

from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import (
    get_input_output_paths, read_input_file, write_output_file,
    init_output_dict, aggregate_verification_status, abort_script,
    verify_wait_telemetry, get_telem_prior_value, parse_telem_input,
    InputError,
)

# The OpenMCT adaptation library is not yet published; guard the import so the
# script reports a clean ERROR instead of crashing at import time.
try:
    from ing_lib_openmct.openmct import (
        OpenMCTAPIClient, IngeniumOpenMCTError, build_query_dict,
        openmct_telemetry_query_func, parse_mcws_time, VALUE_TYPE_BY_DN_EU,
    )
except ImportError:
    OpenMCTAPIClient = None
    IngeniumOpenMCTError = Exception
    build_query_dict = None
    openmct_telemetry_query_func = None
    parse_mcws_time = None
    VALUE_TYPE_BY_DN_EU = {}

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


def build_query(input_dict, entries, verify_wait):
    """
    Build the predict list for verify_wait_telemetry from every entry's
    entry_inputs. The script-level verify_wait is injected into each predict;
    entries with verify_on == 'CHANGE' source their prior_value from the
    input's states.channel_variables map.
    """
    query = []
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        try:
            channel_id = resolve_channel_id(entry_inputs)
            prior_value = None
            if entry_inputs.get('verify_on', 'VALUE') == 'CHANGE':
                prior_value = get_telem_prior_value(input_dict, channel_id)
            normalized = dict(entry_inputs, telem_name=channel_id,
                              verify_wait=verify_wait)
            query.append(build_query_dict(normalized, prior_value=prior_value))
        except InputError as e:
            raise InputError(f'entry {i}: {e}') from e
    return query


def apply_telem_result_to_entry(entry, telem_result):
    """
    Populate an entry's verification_status/entry_outputs from the predict
    result returned by verify_wait_telemetry for that entry.

    ``measured_value`` is sourced from the raw sample (telem_details), the
    value as reported before any bit mask or CHANGE (prior value) evaluation
    is applied to produce ``actual_value``.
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


def update_channel_variables(output_dict, query, predict_results):
    """
    Publish each queried channel's latest actual value into the output's
    states.channel_variables map keyed by channel_id so downstream steps can
    evaluate CHANGE conditions against them. Channels without a current value
    (never populated, e.g. NOT_PRESENT or an aborted verification) are skipped.
    """
    channel_variables = output_dict['states']['channel_variables']
    for predict, result in zip(query, predict_results):
        if result is None:
            continue
        actual_value = result.get('actual_value')
        if actual_value in (None, ''):
            continue
        channel_variables[predict['telem_uuid']] = actual_value


def main():

    # Load custom script input/output paths
    error_msg = 'USAGE: ./wait_verify_channel.py input_file_path output_file_path'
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

    if OpenMCTAPIClient is None:
        abort_script(output_dict, output_file_abs_path,
                     'ingenium-lib-openmct is not installed; '
                     'this step cannot execute')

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

    # Source start_time/timeout/lookback/verify_wait from the script inputs and
    # build the predict list (one per entry).
    try:
        timeout = int(script_inputs.get('timeout', 60))
        lookback = int(script_inputs.get('lookback', 0))
        verify_wait = script_inputs.get('verify_wait', 'WAIT')
        start_time_raw = script_inputs.get('start_time')
        start_time = (parse_mcws_time(start_time_raw)
                      if start_time_raw not in (None, '') else None)
        query = build_query(input_dict, entries, verify_wait)
    except (InputError, ValueError) as e:
        logger.error(f'Failed to build telemetry query: {e}')
        for entry in entries:
            entry['verification_status'] = 'ERROR'
        abort_script(output_dict, output_file_abs_path,
                     f'Telemetry query construction failed: {e}')

    logger.info('Starting telemetry verification: channels=%s timeout=%s '
                'lookback=%s', len(entries), timeout, lookback)

    if entries:
        telemetry_query_func = openmct_telemetry_query_func(
            client, data_path=data_path)
        try:
            # verify_wait_telemetry is an iterator: it yields a snapshot after
            # each poll. Drain it fully, applying/writing each snapshot as it
            # arrives so the output file reflects live progress while a WAIT
            # is still polling, not just the final result.
            for results in verify_wait_telemetry(
                    query, telemetry_query_func, start_time=start_time,
                    timeout=timeout, lookback=lookback):
                output_summary = ''
                for i, entry in enumerate(entries):
                    predict_result = results['predict_results'][i]
                    apply_telem_result_to_entry(entry, predict_result)
                    output_summary += (
                        f"Queried Channel {predict_result.get('telem_uuid')} "
                        f"with status of {entry.get('verification_status')}\n")
                update_channel_variables(
                    output_dict, query, results['predict_results'])
                output_dict['output_summary'] = output_summary
                write_output_file(output_dict, output_file_abs_path)
        except (InputError, IngeniumOpenMCTError) as e:
            logger.error(f'Telemetry verification failed: {e}')
            for entry in entries:
                entry['verification_status'] = 'ERROR'
            abort_script(output_dict, output_file_abs_path,
                         f'Telemetry verification failed: {e}')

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
