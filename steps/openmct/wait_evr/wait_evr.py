"""
Ingenium custom script: wait_evr.py

This script waits for EVR messages via OpenMCT.

Each entry defines one EVR filter (datapath, level, name, event id, and
message substring) and an existence verification condition (EXISTS or
DOES_NOT_EXIST) evaluated by ing_lib.steps.verify_wait_evr against EVR
records polled through the downlink session bound to the entry's 'datapath'
input. Every entry is queried at least once up front, then unresolved
queries are waited out in entry order (each entry's wait is a standalone
poll loop). Per-poll snapshots are applied to the current entry as they
arrive so the output file reflects live progress; on a match the matching
record's fields are copied into the entry's outputs.

"""

from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import (
    get_input_output_paths, read_input_file, write_output_file,
    init_output_dict, aggregate_verification_status, abort_script,
    verify_wait_evr, InputError,
)

# The OpenMCT adaptation library is not yet published; guard the import so the
# script reports a clean ERROR instead of crashing at import time.
try:
    from ing_lib_openmct.openmct import (
        OpenMCTAPIClient, IngeniumOpenMCTError, build_evr_query_dict,
        openmct_evr_query_func, parse_mcws_time,
    )
except ImportError:
    OpenMCTAPIClient = None
    IngeniumOpenMCTError = Exception
    build_evr_query_dict = None
    openmct_evr_query_func = None
    parse_mcws_time = None

# EvrRecord fields copied verbatim from evr_details into entry_outputs
# ('isStale' is handled separately and mapped to the 'is_stale' output)
EVR_DETAIL_FIELDS = (
    'name', 'evr_name', 'module', 'level', 'message', 'metadata_values',
    'metadata_keywords', 'event_id', 'record_type', 'ert', 'scet', 'sclk',
    'lst', 'rct', 'dss_id', 'realtime', 'session_id', 'session_host',
    'from_sse', 'vcid',
)

# All per-entry output fields declared in custom_script.xml
ENTRY_OUTPUT_FIELDS = EVR_DETAIL_FIELDS + ('is_stale',)


def build_query(entries):
    """
    Build the predict for verify_wait_evr from every entry's entry_inputs:
    one standalone existence predict per entry.
    """
    query = []
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        try:
            query.append(build_evr_query_dict(entry_inputs))
        except InputError as e:
            raise InputError(f'entry {i}: {e}') from e
    return query


def apply_evr_result_to_entry(entry, evr_result):
    """
    Populate an entry's verification_status/entry_outputs from the predict
    result returned by verify_wait_evr for that entry. ``evr_details`` is
    the earliest matching record; when absent (PENDING or no match) the
    outputs stay at their defaults.
    """
    evr_details = evr_result.get('evr_details') or {}
    outputs = entry['entry_outputs']

    entry['verification_status'] = evr_result.get('verification_status')
    for field in EVR_DETAIL_FIELDS:
        value = evr_details.get(field)
        outputs[field] = value if value is not None else ''
    is_stale = evr_details.get('isStale')
    outputs['is_stale'] = is_stale if is_stale is not None else ''


def main():

    # Load custom script input/output paths
    error_msg = 'USAGE: ./wait_evr.py input_file_path output_file_path'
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

    # Fetch the open downlink sessions and confirm every entry's data path is
    # bound to one of them (datapath is a per-entry input on this step).
    try:
        client.get_downlink_sessions()
    except IngeniumOpenMCTError as e:
        for entry in entries:
            entry['verification_status'] = 'ERROR'
        abort_script(output_dict, output_file_abs_path,
                     f'Failed to list downlink sessions: {e}')

    available = sorted(client.downlink_sessions)
    bad = []
    for i, entry in enumerate(entries):
        data_path = (entry.get('entry_inputs') or {}).get('datapath')
        if data_path not in client.downlink_sessions:
            bad.append((i, data_path))
            entry['verification_status'] = 'ERROR'

    if bad:
        abort_script(
            output_dict, output_file_abs_path,
            'Invalid data path(s): '
            + ', '.join(f'entry {i}: {dp!r}' for i, dp in bad)
            + f". Available downlink data paths: {available or 'none'}")

    # Source start_time/timeout/lookback from the script inputs and build the
    # predict list (one per entry, built up front so bad inputs fail fast).
    script_inputs = input_dict.get('inputs') or {}
    try:
        timeout = int(script_inputs.get('timeout', 60))
        lookback = int(script_inputs.get('lookback', 0))
        start_time_raw = script_inputs.get('start_time')
        start_time = (parse_mcws_time(start_time_raw)
                      if start_time_raw not in (None, '') else None)
        query = build_query(entries)
    except (InputError, ValueError) as e:
        logger.error(f'Failed to build EVR query: {e}')
        for entry in entries:
            entry['verification_status'] = 'ERROR'
        abort_script(output_dict, output_file_abs_path,
                     f'EVR query construction failed: {e}')

    logger.info('Starting EVR verification: filters=%s timeout=%s '
                'lookback=%s', len(entries), timeout, lookback)

    # Each entry is a standalone query, but the waits are sequential: give
    # every entry one poll up front so each filter is queried at least once
    # before any single entry waits out its window. verify_wait_evr is an
    # iterator that yields a snapshot after each poll - apply/write each as
    # it arrives so the output file reflects live progress. A failed entry
    # is marked ERROR and the remaining entries still run.
    evr_query_func = openmct_evr_query_func(client) if entries else None
    lines = [''] * len(entries)
    pending = []

    def record_poll(i, entry, predict_result):
        apply_evr_result_to_entry(entry, predict_result)
        lines[i] = (f"Queried EVR filter entry-{i} "
                    f"with status of {entry.get('verification_status')}\n")
        output_dict['output_summary'] = ''.join(lines)
        write_output_file(output_dict, output_file_abs_path)

    def mark_entry_error(i, entry, err):
        logger.error(f'EVR verification failed for entry {i}: {err}')
        entry['verification_status'] = 'ERROR'
        lines[i] = f'EVR query for entry-{i} failed: {err}\n'
        output_dict['output_summary'] = ''.join(lines)
        write_output_file(output_dict, output_file_abs_path)

    # First pass: one poll per entry
    for i, entry in enumerate(entries):
        try:
            iterator = iter(verify_wait_evr(
                query[i], evr_query_func, start_time=start_time,
                timeout=timeout, lookback=lookback))
            results = next(iterator)
        except Exception as e:
            mark_entry_error(i, entry, e)
            continue
        record_poll(i, entry, results['predict_result'])
        if not results['complete']:
            pending.append((i, entry, iterator))

    # Second pass: wait out the unresolved entries in order
    for i, entry, iterator in pending:
        try:
            for results in iterator:
                record_poll(i, entry, results['predict_result'])
        except Exception as e:
            mark_entry_error(i, entry, e)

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
