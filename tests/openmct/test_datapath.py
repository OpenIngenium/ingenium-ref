"""
Tests for steps/openmct/datapath/datapath.py

`main()` reads/writes files via ing_lib.steps helpers and drives an
OpenMCTAPIClient; those dependencies are mocked here so tests focus on the
step's session reconciliation (assign vs. open vs. already-bound), input
validation, and the states.variables.datapath bookkeeping.
"""
import pytest

import datapath


COMMAND_SESSION = {
    'sessionId': 10,
    'startTime': '2026-229T22:00:10.000',
    'parameters': {'venueType': 'TEST'},
    'topic': 'cmd_topic',
    'host': 'cmdhost',
    'tags': ['other_tag'],
}
DOWNLINK_SESSION = {
    'sessionId': 20,
    'startTime': '2026-229T22:00:11.000',
    'parameters': {'venueType': 'TEST'},
    'state': 'active',
    'topic': 'dl_topic',
    'host': 'dlhost',
    'tags': ['other_tag'],
}


def make_entry(session_type='COMMAND', session_id=10,
               datapath='ops/flight/cmd1'):
    return {
        'entry_inputs': {
            'session_type': session_type,
            'session_id': session_id,
            'datapath': datapath,
        },
    }


def make_input(entries=None, states=None):
    if entries is None:
        entries = [make_entry()]
    input_dict = {'inputs': {}, 'entries': entries}
    if states is not None:
        input_dict['states'] = states
    return input_dict


def make_states(variables=None):
    return {
        'variables': variables or {},
        'channel_variables': {},
        'manual_input_variables': {},
        'mil_1553_variables': {},
    }


@pytest.fixture(autouse=True)
def mock_io(mocker):
    """Mock the file I/O helpers used by main() so no real files are touched."""
    mocker.patch.object(datapath, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(datapath, 'write_output_file')
    return write_mock


def set_input(mocker, input_dict):
    mocker.patch.object(datapath, 'read_input_file', return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, command_sessions=None, downlink_sessions=None):
    client = mocker.Mock()
    client.get_command_sessions.return_value = list(command_sessions or [])
    client.get_downlink_sessions.return_value = list(downlink_sessions or [])
    mocker.patch.object(datapath, 'OpenMCTAPIClient', return_value=client)
    return client


def tagged(session, datapath_value):
    """A session dict carrying the given datapath tag."""
    return dict(session, tags=[datapath_value])


class TestDatapathGating:
    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        mocker.patch.object(datapath, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            datapath.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_list_sessions_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.get_command_sessions.side_effect = \
            datapath.IngeniumOpenMCTError('proxy down')

        with pytest.raises(SystemExit) as excinfo:
            datapath.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'Failed to list open sessions' in output['output_summary']


class TestAssign:
    def test_assigns_datapath_when_session_lacks_it(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker, command_sessions=[COMMAND_SESSION])
        updated = tagged(COMMAND_SESSION, 'ops/flight/cmd1')
        client.assign_command_data_path.return_value = updated

        datapath.main()

        client.assign_command_data_path.assert_called_once_with(
            10, 'ops/flight/cmd1')
        output = last_output_dict(mock_io)
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert output['custom_script_status'] == 'PASS'
        outputs = entry['entry_outputs']
        assert outputs['assigned_session_id'] == 10
        assert outputs['host'] == 'cmdhost'
        assert outputs['tags'] == '["ops/flight/cmd1"]'
        assert {'ops/flight/cmd1': 10} in \
            output['states']['variables']['datapath']['command']

    def test_already_bound_session_passes_without_assign(
            self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(
            mocker, command_sessions=[tagged(COMMAND_SESSION, 'ops/flight/cmd1')])

        datapath.main()

        client.assign_command_data_path.assert_not_called()
        client.open_command_session.assert_not_called()
        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'PASS'

    def test_assigns_downlink_datapath(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(session_type='DOWNLINK', session_id=20,
                       datapath='ops/flight/tlm1')]))
        client = make_client(mocker, downlink_sessions=[DOWNLINK_SESSION])
        updated = tagged(DOWNLINK_SESSION, 'ops/flight/tlm1')
        client.assign_downlink_data_path.return_value = updated

        datapath.main()

        client.assign_downlink_data_path.assert_called_once_with(
            20, 'ops/flight/tlm1')
        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['state'] == 'active'

    def test_request_error_marks_entry_fail(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker, command_sessions=[COMMAND_SESSION])
        client.assign_command_data_path.side_effect = \
            datapath.OpenMCTRequestError('tag rejected', status_code=400)

        datapath.main()

        output = last_output_dict(mock_io)
        assert output['entries'][0]['verification_status'] == 'FAIL'
        assert output['custom_script_status'] == 'FAIL'
        assert output['states']['variables']['datapath']['command'] == []

    def test_datapath_error_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker, command_sessions=[COMMAND_SESSION])
        client.assign_command_data_path.side_effect = \
            datapath.IngeniumOpenMCTError('datapath held by another session')

        datapath.main()

        output = last_output_dict(mock_io)
        assert output['entries'][0]['verification_status'] == 'ERROR'
        assert output['custom_script_status'] == 'ERROR'


class TestOpen:
    def test_opens_command_session_when_missing(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        opened = tagged(dict(COMMAND_SESSION, sessionId=11), 'ops/flight/cmd1')
        client.open_command_session.return_value = {
            'sessionIds': [11], 'startTime': '2026-229T22:00:12.000'}
        # First listing empty, refresh after the open returns the new session
        client.get_command_sessions.side_effect = [[], [opened]]

        datapath.main()

        client.open_command_session.assert_called_once_with(
            session_ids=[10], data_path='ops/flight/cmd1')
        client.assign_command_data_path.assert_not_called()
        output = last_output_dict(mock_io)
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['assigned_session_id'] == 11
        assert {'ops/flight/cmd1': 11} in \
            output['states']['variables']['datapath']['command']

    def test_opens_downlink_session_when_missing(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(session_type='DOWNLINK', session_id=20,
                       datapath='ops/flight/tlm1')]))
        client = make_client(mocker)
        opened = tagged(DOWNLINK_SESSION, 'ops/flight/tlm1')
        client.open_downlink_session.return_value = [opened]
        client.get_downlink_sessions.side_effect = [[], [opened]]

        datapath.main()

        client.open_downlink_session.assert_called_once_with(
            session_ids=[20], data_path='ops/flight/tlm1')
        output = last_output_dict(mock_io)
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['assigned_session_id'] == 20
        assert {'ops/flight/tlm1': 20} in \
            output['states']['variables']['datapath']['downlink']

    def test_open_with_no_returned_ids_falls_back_to_entry_id(
            self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.open_command_session.return_value = {'sessionIds': []}
        # The refresh finds no sessions, so only assigned_session_id is set
        client.get_command_sessions.side_effect = [[], []]

        datapath.main()

        output = last_output_dict(mock_io)
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['assigned_session_id'] == 10
        assert {'ops/flight/cmd1': 10} in \
            output['states']['variables']['datapath']['command']


class TestValidation:
    def test_invalid_session_type_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(session_type='BOGUS')]))
        client = make_client(mocker, command_sessions=[COMMAND_SESSION])

        datapath.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.assign_command_data_path.assert_not_called()
        client.open_command_session.assert_not_called()

    def test_invalid_session_id_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[make_entry(session_id='abc')]))
        client = make_client(mocker, command_sessions=[COMMAND_SESSION])

        datapath.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.assign_command_data_path.assert_not_called()

    def test_missing_datapath_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[make_entry(datapath='')]))
        client = make_client(mocker, command_sessions=[COMMAND_SESSION])

        datapath.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.assign_command_data_path.assert_not_called()

    def test_continues_after_failed_entry(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(session_type='BOGUS'), make_entry()]))
        make_client(mocker,
                    command_sessions=[
                        tagged(COMMAND_SESSION, 'ops/flight/cmd1')])

        datapath.main()

        output = last_output_dict(mock_io)
        assert output['entries'][0]['verification_status'] == 'ERROR'
        assert output['entries'][1]['verification_status'] == 'PASS'
        assert output['custom_script_status'] == 'ERROR'


class TestDatapathState:
    def test_input_state_carried_forward_and_updated(self, mocker, mock_io):
        set_input(mocker, make_input(
            states=make_states(variables={
                'datapath': {'command': [{'ops/flight/cmd0': 8}]},
                'unrelated': 'value'})))
        make_client(mocker,
                    command_sessions=[tagged(COMMAND_SESSION,
                                             'ops/flight/cmd1')])

        datapath.main()

        output = last_output_dict(mock_io)
        variables = output['states']['variables']
        assert variables['unrelated'] == 'value'
        bindings = variables['datapath']
        assert bindings['command'] == [{'ops/flight/cmd0': 8},
                                       {'ops/flight/cmd1': 10}]
        assert bindings['downlink'] == []

    def test_existing_binding_refreshed_not_duplicated(self, mocker, mock_io):
        set_input(mocker, make_input(
            states=make_states(variables={
                'datapath': {'command': [{'ops/flight/cmd1': 99}]}})))
        make_client(mocker,
                    command_sessions=[tagged(COMMAND_SESSION,
                                             'ops/flight/cmd1')])

        datapath.main()

        bindings = last_output_dict(mock_io)['states']['variables']['datapath']
        assert bindings['command'] == [{'ops/flight/cmd1': 10}]

    def test_missing_states_tolerated(self, mocker, mock_io):
        set_input(mocker, make_input())
        make_client(mocker,
                    command_sessions=[tagged(COMMAND_SESSION,
                                             'ops/flight/cmd1')])

        datapath.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        assert output['states']['variables']['datapath'] == {
            'command': [{'ops/flight/cmd1': 10}], 'downlink': []}
