"""
Ingenium custom script: datapath.py

Binds datapaths to OpenMCT command or downlink sessions. For each entry
(session_type COMMAND or DOWNLINK, session_id, datapath) the step compares
the sessions currently open at the proxy with the requested binding:

* Session open but missing the datapath tag -> the datapath is assigned to
  the session via assign_command_data_path / assign_downlink_data_path.
* Session not open -> a new session is started, attached to the given
  session id and tagged with the datapath.
* Session already carrying the datapath -> nothing to change (PASS).

Datapath bindings are tracked under states.variables.datapath in the
output, as 'command'/'downlink' lists of {datapath: session_id} mappings.
Incoming state is carried forward and updated with the bindings this step
produces so the structure propagates between steps.
"""

from copy import deepcopy
import json

from ing_lib.logs import get_logger, init_console_logger

# Log Level set via ING_LOG_LEVEL environment variable (defaults)
init_console_logger()
logger = get_logger(__name__)

from ing_lib.steps import (
    get_input_output_paths, read_input_file, write_output_file,
    init_output_dict, aggregate_verification_status, abort_script,
)

# The OpenMCT adaptation library is not yet published; guard the import so the
# script reports a clean ERROR instead of crashing at import time.
try:
    from ing_lib_openmct.openmct import (
        OpenMCTAPIClient, IngeniumOpenMCTError, OpenMCTRequestError,
        SESSION_TYPE_COMMAND, SESSION_TYPE_DOWNLINK,
    )
except ImportError:
    OpenMCTAPIClient = None
    IngeniumOpenMCTError = Exception
    OpenMCTRequestError = Exception
    SESSION_TYPE_COMMAND = 'command'
    SESSION_TYPE_DOWNLINK = 'downlink'

# All per-entry output fields declared in custom_script.xml
ENTRY_OUTPUT_FIELDS = (
    'assigned_session_id', 'start_time', 'parameters', 'state',
    'topic', 'host', 'tags',
)

# Entry session_type symbolic -> session type key used in the datapath state
# structure and by the ing_lib_openmct session APIs
SESSION_TYPE_KEYS = {
    'COMMAND': SESSION_TYPE_COMMAND,
    'DOWNLINK': SESSION_TYPE_DOWNLINK,
}
VALID_SESSION_TYPES = tuple(SESSION_TYPE_KEYS)


def session_index(sessions):
    """Index a list of session dicts by sessionId."""
    return {session.get('sessionId'): session for session in sessions
            if session.get('sessionId') is not None}


def list_sessions(client, type_key):
    """Return the proxy's open sessions of the given type."""
    if type_key == SESSION_TYPE_COMMAND:
        return client.get_command_sessions()
    return client.get_downlink_sessions()


def assign_datapath(client, type_key, session_id, datapath):
    """Tag datapath onto an open session of the given type; returns the
    updated session record."""
    if type_key == SESSION_TYPE_COMMAND:
        return client.assign_command_data_path(session_id, datapath)
    return client.assign_downlink_data_path(session_id, datapath)


def open_session(client, type_key, session_id, datapath):
    """
    Start a session of the given type attached to session_id and tagged with
    datapath. Returns the bound session id (the first id the proxy reports,
    falling back to the requested session_id).
    """
    if type_key == SESSION_TYPE_COMMAND:
        result = client.open_command_session(session_ids=[session_id],
                                             data_path=datapath)
        opened = result.get('sessionIds') or []
    else:
        result = client.open_downlink_session(session_ids=[session_id],
                                              data_path=datapath)
        opened = [session.get('sessionId') for session in result
                  if session.get('sessionId') is not None]
    return opened[0] if opened else session_id


def record_datapath_binding(datapath_state, type_key, datapath, session_id):
    """Insert or refresh a {datapath: session_id} mapping in the
    states.variables.datapath structure."""
    bindings = datapath_state.setdefault(type_key, [])
    for binding in bindings:
        if isinstance(binding, dict) and datapath in binding:
            binding[datapath] = session_id
            return
    bindings.append({datapath: session_id})


def apply_session_to_entry(entry, session):
    """Copy the session record fields into the entry's outputs."""
    outputs = entry['entry_outputs']
    outputs['assigned_session_id'] = session.get('sessionId', '')
    outputs['start_time'] = session.get('startTime', '')
    parameters = session.get('parameters')
    outputs['parameters'] = (json.dumps(parameters)
                             if parameters is not None else '')
    outputs['state'] = session.get('state', '')
    outputs['topic'] = session.get('topic', '')
    outputs['host'] = session.get('host', '')
    tags = session.get('tags')
    outputs['tags'] = json.dumps(tags) if tags is not None else ''


def mark_entry(entry, status, msg):
    """Log msg and set the entry's verification_status."""
    logger.error(msg)
    entry['verification_status'] = status


def process_datapath_entry(client, sessions, datapath_state, entry):
    """
    Reconcile one entry's datapath binding against the proxy's open sessions
    and update the entry in place. ``sessions`` maps 'command'/'downlink' to
    a sessionId -> session-dict index and is refreshed after a session is
    opened. ``datapath_state`` is the output's states.variables.datapath
    structure, updated with the resulting binding on success.
    """
    entry_inputs = entry.get('entry_inputs') or {}
    session_type = str(entry_inputs.get('session_type') or '').upper()
    datapath = str(entry_inputs.get('datapath') or '').strip()

    try:
        session_id = int(entry_inputs.get('session_id'))
    except (TypeError, ValueError):
        session_id = None

    type_key = SESSION_TYPE_KEYS.get(session_type)
    if type_key is None:
        mark_entry(entry, 'ERROR',
                   f"Invalid session_type "
                   f"{entry_inputs.get('session_type')!r}: expected one of "
                   f"{VALID_SESSION_TYPES}")
        return
    if session_id is None or session_id < 0:
        mark_entry(entry, 'ERROR',
                   f"Invalid session_id {entry_inputs.get('session_id')!r}: "
                   'expected a non-negative integer')
        return
    if not datapath:
        mark_entry(entry, 'ERROR', 'datapath is required')
        return

    index = sessions[type_key]
    bound_id = session_id

    try:
        session = index.get(session_id)
        if session is not None:
            if datapath in (session.get('tags') or []):
                logger.info(f"Datapath {datapath!r} already bound to "
                            f"{type_key} session {session_id}")
            else:
                logger.info(f"Assigning datapath {datapath!r} to {type_key} "
                            f"session {session_id}")
                session = assign_datapath(client, type_key, session_id,
                                          datapath)
                index[session_id] = session
        else:
            logger.info(f"No open {type_key} session {session_id}; starting "
                        f"one with datapath {datapath!r}")
            bound_id = open_session(client, type_key, session_id, datapath)
            # Refresh the index so the new session's record is available
            index.clear()
            index.update(session_index(list_sessions(client, type_key)))
            session = index.get(bound_id)
    except OpenMCTRequestError as e:
        mark_entry(entry, 'FAIL',
                   f'Failed to bind datapath {datapath!r} to {type_key} '
                   f'session {session_id}: {e}')
        return
    except (IngeniumOpenMCTError, ValueError) as e:
        mark_entry(entry, 'ERROR',
                   f'Error binding datapath {datapath!r} to {type_key} '
                   f'session {session_id}: {e}')
        return

    record_datapath_binding(datapath_state, type_key, datapath, bound_id)
    if session is not None:
        apply_session_to_entry(entry, session)
    else:
        entry['entry_outputs']['assigned_session_id'] = bound_id
    entry['verification_status'] = 'PASS'


def main():

    # Load custom script input/output paths
    error_msg = 'USAGE: ./datapath.py input_file_path output_file_path'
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

    # Carry the input's states.variables forward, seeding the datapath
    # binding structure this step maintains (tolerating absent or malformed
    # state).
    variables = output_dict['states']['variables']
    variables.update(deepcopy(
        (input_dict.get('states') or {}).get('variables') or {}))
    datapath_state = variables.get('datapath')
    if not isinstance(datapath_state, dict):
        datapath_state = {}
        variables['datapath'] = datapath_state
    for type_key in (SESSION_TYPE_COMMAND, SESSION_TYPE_DOWNLINK):
        if not isinstance(datapath_state.get(type_key), list):
            datapath_state[type_key] = []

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
        logger.debug('OpenMCT client initialization exception details',
                     exc_info=True)
        abort_script(output_dict, output_file_abs_path,
                     f'Failed to initialize OpenMCT client: {e}')

    # Fetch the sessions currently open at the proxy, indexed by session id
    # and split by type.
    try:
        sessions = {
            SESSION_TYPE_COMMAND:
                session_index(client.get_command_sessions()),
            SESSION_TYPE_DOWNLINK:
                session_index(client.get_downlink_sessions()),
        }
    except IngeniumOpenMCTError as e:
        abort_script(output_dict, output_file_abs_path,
                     f'Failed to list open sessions: {e}')

    # Process each datapath binding entry
    output_summary = ''
    for i, entry in enumerate(entries):
        entry_inputs = entry.get('entry_inputs') or {}
        logger.info(f'Processing datapath binding {i + 1} of {len(entries)}')

        process_datapath_entry(client, sessions, datapath_state, entry)

        output_summary += (
            f"Bound {entry_inputs.get('datapath')} to "
            f"{entry_inputs.get('session_type')} session "
            f"{entry_inputs.get('session_id')} with status "
            f"{entry.get('verification_status')}\n")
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
