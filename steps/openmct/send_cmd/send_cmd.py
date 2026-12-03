"""
Ingenium custom script: send_cmd.py

This script sends commands to the vehicle via OpenMCT.

For each entry the script dispatches a hardware (HW) or flight software
(FSW) command through the command session bound to the step's datapath.
When 'verify_receipt' is checked, the command-count telemetry channel for
the command type (OPENMCT_FSW_CMD_COUNT_CHANNEL /
OPENMCT_HW_CMD_COUNT_CHANNEL) is sampled for a fresh baseline before
dispatch and then watched for a +1 increment, measured from the dispatch
time, until 'verify_timeout' seconds elapse. 'command_delay' seconds are
slept after each entry before the next is dispatched.
"""

import os
import time
from datetime import datetime, timezone
from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import (
    get_input_output_paths, read_input_file, write_output_file,
    init_output_dict, aggregate_verification_status, abort_script,
    verify_wait_telemetry, InputError,
)
from ing_lib_openmct.openmct import (
    OpenMCTAPIClient, IngeniumOpenMCTError, OpenMCTRequestError,
    openmct_telemetry_query_func,
)

# Environment variables carrying the command-count telemetry channel ids
# used by verify_receipt, one per command type
FSW_CMD_COUNT_CHANNEL_ENV = 'OPENMCT_FSW_CMD_COUNT_CHANNEL'
HW_CMD_COUNT_CHANNEL_ENV = 'OPENMCT_HW_CMD_COUNT_CHANNEL'

# Seconds the baseline count query waits for a fresh sample before giving up
BASELINE_QUERY_TIMEOUT = 60

# Seconds slept after each entry when command_delay is absent/invalid
DEFAULT_COMMAND_DELAY = 0.0

DEFAULT_VERIFY_TIMEOUT = 30

VALID_COMMAND_TYPES = ('HW', 'FSW')

_TRUE_STRINGS = {'true', '1', 'yes', 'on'}


def parse_bool(value, default=False):
    """Coerce a BOOL entry input (already-bool or a 'true'/'false' string)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE_STRINGS


def parse_command_delay(value):
    """Return the entry's command_delay in seconds, defaulting to
    DEFAULT_COMMAND_DELAY on a missing/invalid value."""
    try:
        delay = float(value)
    except (TypeError, ValueError):
        delay = None
    if delay is None or delay < 0:
        if value not in (None, ''):
            logger.warning(f'Invalid command_delay {value!r}; '
                           f'using {DEFAULT_COMMAND_DELAY}s')
        return DEFAULT_COMMAND_DELAY
    return delay


def count_channel_for(command_type):
    """Return the command-count channel id for the command type, read from
    the matching environment variable (None if unset)."""
    env_var = (FSW_CMD_COUNT_CHANNEL_ENV if command_type == 'FSW'
               else HW_CMD_COUNT_CHANNEL_ENV)
    return os.getenv(env_var)


def baseline_predict(channel_id):
    """One-shot predict returning the latest sample of the count channel."""
    return {'telem_uuid': channel_id,
            'verify_wait': 'VERIFY',
            'dn_eu': 'DN',
            'verification_condition': 'RECORD',
            'verification_values': []}


def increment_predict(channel_id, prior_value):
    """Wait predict passing when the count channel reads prior_value + 1."""
    return {'telem_uuid': channel_id,
            'verify_wait': 'WAIT',
            'dn_eu': 'DN',
            'verification_condition': 'EQUAL',
            'verification_values': ['1'],
            'prior_value': prior_value}


def run_predict(query_func, predict, start_time, timeout):
    """
    Drive one verify_wait_telemetry query to completion and return the
    terminal predict result. Polls are spaced internally by
    ing_lib.steps.TELEMETRY_POLL_INTERVAL.
    """
    result = None
    for snapshot in verify_wait_telemetry(
            [predict], query_func, start_time=start_time,
            timeout=timeout, lookback=0):
        result = snapshot['predict_results'][0]
        if snapshot['query_complete']:
            break
    return result


def mark_entry(entry, status, msg):
    """Log msg, set the entry's verification_status and fail cmd_status."""
    logger.error(msg)
    entry['entry_outputs']['cmd_status'] = 'fail'
    entry['verification_status'] = status


def process_command_entry(client, query_func, data_path, entry):
    """
    Dispatch one command entry and update it in place with the dispatch
    result and (when verify_receipt is set) the count-channel verification.
    """
    entry_inputs = entry.get('entry_inputs') or {}
    outputs = entry['entry_outputs']

    command_type = str(entry_inputs.get('command_type') or 'FSW').upper()
    command_string = str(entry_inputs.get('command_string') or '').strip()
    verify_receipt = parse_bool(entry_inputs.get('verify_receipt'))

    try:
        verify_timeout = int(entry_inputs.get('verify_timeout')
                             or DEFAULT_VERIFY_TIMEOUT)
    except (TypeError, ValueError):
        verify_timeout = None

    if command_type not in VALID_COMMAND_TYPES:
        mark_entry(entry, 'ERROR',
                   f"Invalid command_type {entry_inputs.get('command_type')!r}: "
                   f'expected one of {VALID_COMMAND_TYPES}')
        return

    if not command_string:
        mark_entry(entry, 'ERROR', 'command_string is required')
        return
    if verify_timeout is None:
        mark_entry(entry, 'ERROR',
                   f"Invalid verify_timeout {entry_inputs.get('verify_timeout')!r}")
        return

    # When verifying, establish the command-count baseline from a fresh
    # sample of the count channel before the command is dispatched.
    count_channel = None
    baseline = None
    if verify_receipt:

        count_channel = count_channel_for(command_type)
        if not count_channel:
            env_var = (FSW_CMD_COUNT_CHANNEL_ENV if command_type == 'FSW'
                       else HW_CMD_COUNT_CHANNEL_ENV)
            mark_entry(entry, 'ERROR',
                       f'verify_receipt requested but {env_var} is not set; '
                       'command not sent')
            return

        try:
            result = run_predict(query_func, baseline_predict(count_channel),
                                 datetime.now(timezone.utc),
                                 BASELINE_QUERY_TIMEOUT)
        except (IngeniumOpenMCTError, InputError) as e:
            mark_entry(entry, 'ERROR',
                       f'Baseline count query failed on {count_channel}: {e}; '
                       'command not sent')
            return

        try:
            baseline = float(result.get('actual_value'))
        except (TypeError, ValueError):
            baseline = None
        if result.get('verification_status') != 'PASS' or baseline is None:
            mark_entry(entry, 'FAIL',
                       f'Could not establish a command-count baseline from '
                       f'{count_channel}; command not sent')
            return

        outputs['cmd_count'] = baseline
        logger.info(f'Baseline command count on {count_channel}: {baseline}')

    try:
        if command_type == 'FSW':
            dispatch = client.send_fsw_command_dp(data_path, command_string)
        else:
            dispatch = client.send_hw_command_dp(data_path, command_string)

    except OpenMCTRequestError as e:
        mark_entry(entry, 'FAIL', f'{command_type} command rejected: {e}')
        return

    except (IngeniumOpenMCTError, ValueError) as e:
        mark_entry(entry, 'ERROR', f'{command_type} command dispatch failed: {e}')
        return

    t_sent = datetime.now(timezone.utc)
    outputs['cmd_status'] = 'success'
    outputs['command_id'] = dispatch.get('commandId', '')
    outputs['requested'] = dispatch.get('requested', '')
    outputs['timestamp'] = dispatch.get('dispatchTime', '')

    if not verify_receipt:
        entry['verification_status'] = 'PASS'
        return

    # Wait for the count channel to increment by 1, measured from t_sent.
    try:
        result = run_predict(query_func,
                             increment_predict(count_channel, baseline),
                             t_sent, verify_timeout)
    except (IngeniumOpenMCTError, InputError) as e:
        mark_entry(entry, 'ERROR',
                   f'Verification query failed on {count_channel}: {e}')
        return

    telem_details = result.get('telem_details') or {}
    if telem_details.get('raw_value') is not None:
        outputs['cmd_count'] = telem_details['raw_value']

    status = result.get('verification_status')
    if status == 'PASS':
        entry['verification_status'] = 'PASS'
        logger.info(f'Command receipt verified on {count_channel}: '
                    f'{baseline} -> {outputs["cmd_count"]}')
    else:
        entry['verification_status'] = status if status in ('FAIL', 'ERROR') else 'FAIL'
        logger.error(f'Command receipt not verified on {count_channel} '
                     f'within {verify_timeout}s (baseline {baseline})')


def main():

    # Load custom script input/output paths
    error_msg = 'USAGE: ./send_cmd.py input_file_path output_file_path'
    input_file_abs_path, output_file_abs_path = get_input_output_paths(error_msg)

    logger.info(f'input_file_abs_path: {input_file_abs_path}')
    logger.info(f'output_file_abs_path: {output_file_abs_path}')

    # Read the input file
    logger.info('Reading custom script inputs')
    input_dict = read_input_file(input_file_abs_path)

    # Initialize output data
    output_dict = init_output_dict(
        input_dict,
        entry_outputs={'cmd_status': '', 'timestamp': '', 'command_id': '',
                       'requested': '', 'cmd_count': ''})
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

    # Fetch the open command sessions and confirm the data path this step was
    # given is bound to one of them.
    try:
        client.get_command_sessions()
    except IngeniumOpenMCTError as e:
        abort_script(output_dict, output_file_abs_path,
                     f'Failed to list command sessions: {e}')

    data_path = (input_dict.get('inputs') or {}).get('datapath')
    available = sorted(client.cmd_sessions)
    if data_path not in client.cmd_sessions:
        abort_script(
            output_dict, output_file_abs_path,
            f"Data path {data_path!r} is not bound to any open command "
            f"session. Available command data paths: {available or 'none'}")

    logger.info(f"Data path {data_path!r} is bound to command session "
                f"{client.cmd_sessions[data_path]}")

    # If any entry verifies receipt the datapath must also be bound to a
    # downlink session for the count-channel queries.
    needs_verify = any(
        parse_bool((e.get('entry_inputs') or {}).get('verify_receipt'))
        for e in entries)
    query_func = None
    if needs_verify:
        try:
            client.get_downlink_sessions()
        except IngeniumOpenMCTError as e:
            abort_script(output_dict, output_file_abs_path,
                         f'Failed to list downlink sessions: {e}')
        available = sorted(client.downlink_sessions)
        if data_path not in client.downlink_sessions:
            abort_script(
                output_dict, output_file_abs_path,
                f"Data path {data_path!r} is not bound to any open downlink "
                f"session. Available downlink data paths: "
                f"{available or 'none'}")
        query_func = openmct_telemetry_query_func(client, data_path=data_path)

    # Process each command entry
    output_summary = ''
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        logger.info(f'Processing command {i + 1} of {len(entries)}')

        process_command_entry(client, query_func, data_path, entry)
        logger.info(f"Command completed: entry={i + 1}/{len(entries)} "
                    f"status={entry.get('verification_status')}")

        output_summary += (
            f"Sent {entry_inputs.get('command_type', 'FSW')} command "
            f"{entry_inputs.get('command_string')} with status "
            f"{entry.get('verification_status')}\n")
        output_dict['output_summary'] = output_summary
        write_output_file(output_dict, output_file_abs_path)

        # Wait command_delay seconds between entries (not after the last)
        if i < len(entries) - 1:
            delay = parse_command_delay(entry_inputs.get('command_delay'))
            if delay:
                logger.debug(f'Waiting {delay}s before the next command')
                time.sleep(delay)

    # Report final custom_script_status
    output_dict['custom_script_status'] = aggregate_verification_status(entries)
    logger.info(f'Final status: {output_dict["custom_script_status"]}')
    write_output_file(output_dict, output_file_abs_path)


if __name__ == '__main__':
    main()
