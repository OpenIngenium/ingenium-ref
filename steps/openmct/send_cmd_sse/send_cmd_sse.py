"""
Ingenium custom script: send_cmd_sse.py

This script sends commands to the simulation via OpenMCT SSE.

For each entry the script dispatches a simulator command through the
command session bound to the step's datapath. 'command_delay' seconds are
slept after each entry before the next is dispatched.
"""

import time
from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import (
    get_input_output_paths, read_input_file, write_output_file,
    init_output_dict, aggregate_verification_status, abort_script,
)
from ing_lib_openmct.openmct import (
    OpenMCTAPIClient, IngeniumOpenMCTError, OpenMCTRequestError,
)

# Seconds slept after each entry when command_delay is absent/invalid
DEFAULT_COMMAND_DELAY = 0.0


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


def mark_entry(entry, status, msg):
    """Log msg, set the entry's verification_status and fail cmd_status."""
    logger.error(msg)
    entry['entry_outputs']['cmd_status'] = 'fail'
    entry['verification_status'] = status


def process_command_entry(client, data_path, entry):
    """
    Dispatch one command entry and update it in place with the dispatch
    result.
    """
    entry_inputs = entry.get('entry_inputs') or {}
    outputs = entry['entry_outputs']

    command_string = str(entry_inputs.get('command_string') or '').strip()

    if not command_string:
        mark_entry(entry, 'ERROR', 'command_string is required')
        return

    try:
        dispatch = client.send_sim_command_dp(data_path, command_string)

    except OpenMCTRequestError as e:
        mark_entry(entry, 'FAIL', f'Simulator command rejected: {e}')
        return

    except (IngeniumOpenMCTError, ValueError) as e:
        mark_entry(entry, 'ERROR', f'Simulator command dispatch failed: {e}')
        return

    outputs['cmd_status'] = 'success'
    outputs['command_id'] = dispatch.get('commandId', '')
    outputs['requested'] = dispatch.get('requested', '')
    outputs['timestamp'] = dispatch.get('dispatchTime', '')
    entry['verification_status'] = 'PASS'


def main():

    # Load custom script input/output paths
    error_msg = 'USAGE: ./send_cmd_sse.py input_file_path output_file_path'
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
                       'requested': ''})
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

    # Process each command entry
    output_summary = ''
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        logger.info(f'Processing command {i + 1} of {len(entries)}')

        process_command_entry(client, data_path, entry)
        logger.info(f"Command completed: entry={i + 1}/{len(entries)} "
                    f"status={entry.get('verification_status')}")

        output_summary += (
            f"Sent sim command {entry_inputs.get('command_string')} "
            f"with status {entry.get('verification_status')}\n")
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
