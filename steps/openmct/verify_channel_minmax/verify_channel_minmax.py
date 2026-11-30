"""
Ingenium custom script: verify_channel_minmax.py

This script verifies a telemetry channel's minimum or maximum value over a
time window via OpenMCT.

TODO(openmct): This script is a stub. The input/output contract is
defined in custom_script.xml, but the OpenMCT adaptation library
(ingenium-lib-openmct / ing_lib_openmct) does not exist yet. Until it is
in place the script initializes its output and reports ERROR when executed.

"""

import sys
import copy
from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import get_input_output_paths, read_input_file, write_output_file

# The OpenMCT adaptation library is not yet published; guard the import so the
# script reports a clean ERROR instead of crashing at import time.
try:
    from ing_lib_openmct.openmct import OpenMCTAPIClient, IngeniumOpenMCTError
except ImportError:
    OpenMCTAPIClient = None
    IngeniumOpenMCTError = Exception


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
    entries = copy.deepcopy(input_dict.get('entries', []))
    for entry in entries:
        entry['verification_status'] = 'PENDING'
        entry['entry_outputs'] = {}

    output_dict = {
        'custom_script_status': 'PENDING',
        'entries': entries
    }

    # Write initial output
    write_output_file(output_dict, output_file_abs_path)
    logger.info('Output file was initialized')

    if OpenMCTAPIClient is None:
        msg = 'ingenium-lib-openmct is not installed; this step is a stub and cannot execute'
        logger.error(msg)
        for entry in entries:
            entry['verification_status'] = 'ERROR'
        output_dict['output_summary'] = msg
        output_dict['custom_script_status'] = 'ERROR'
        write_output_file(output_dict, output_file_abs_path)
        sys.exit(-1)

    try:
        client = OpenMCTAPIClient()
    except Exception as e:
        logger.debug('OpenMCT client initialization exception details', exc_info=True)
        logger.error(f'Failed to initialize OpenMCT client: {e}')
        output_dict['custom_script_status'] = 'ERROR'
        write_output_file(output_dict, output_file_abs_path)
        sys.exit(-1)

    # First action: fetch the open downlink sessions and confirm every entry's
    # data path is bound to one of them.
    try:
        client.get_downlink_sessions()
    except IngeniumOpenMCTError as e:
        logger.error(f'Failed to list downlink sessions: {e}')
        for entry in entries:
            entry['verification_status'] = 'ERROR'
        output_dict['output_summary'] = f'Failed to list downlink sessions: {e}'
        output_dict['custom_script_status'] = 'ERROR'
        write_output_file(output_dict, output_file_abs_path)
        sys.exit(-1)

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
        logger.error(msg)
        output_dict['output_summary'] = msg
        output_dict['custom_script_status'] = 'ERROR'
        write_output_file(output_dict, output_file_abs_path)
        sys.exit(-1)

    # TODO(openmct): implement the step logic against the OpenMCT client once
    # its API is defined, e.g.:
    #   client = OpenMCTAPIClient()
    #   for entry in entries:
    #       query the channel's min or max value over the start_time/end_time/
    #       timeout window (any two of which define the window) and evaluate it
    #       against verification_condition
    #       write_output_file(output_dict, output_file_abs_path)
    #   aggregate entry verification_status values into custom_script_status
    try:
        raise NotImplementedError('verify_channel_minmax is a stub; OpenMCT step logic not yet implemented')
    except (IngeniumOpenMCTError, NotImplementedError) as e:
        logger.error(f'OpenMCT step failed: {e}')
        output_dict['output_summary'] = str(e)
        output_dict['custom_script_status'] = 'ERROR'
        write_output_file(output_dict, output_file_abs_path)
        sys.exit(-1)


if __name__ == '__main__':
    main()
