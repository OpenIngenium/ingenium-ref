"""
Tests for steps/openmct/send_cmd/send_cmd.py

`main()` reads/writes files via ing_lib.steps helpers and drives an
OpenMCTAPIClient; those dependencies are mocked here so tests focus on the
step's datapath validation gate.
"""
import pytest

import send_cmd


def make_input(datapath='ops/flight/datapath1', entries=None):
    if entries is None:
        entries = [make_entry()]
    return {'inputs': {'datapath': datapath}, 'entries': entries}


def make_entry(command_string='EXAMPLE__CMD with ARG1 5'):
    return {
        'entry_inputs': {
            'command_type': 'FSW',
            'command_string': command_string,
            'verify_receipt': False,
            'verify_timeout': 30,
        },
    }


@pytest.fixture(autouse=True)
def mock_io(mocker):
    """Mock the file I/O helpers used by main() so no real files are touched."""
    mocker.patch.object(send_cmd, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(send_cmd, 'write_output_file')
    return write_mock


def set_input(mocker, input_dict):
    mocker.patch.object(send_cmd, 'read_input_file', return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, cmd_sessions):
    client = mocker.Mock()
    client.cmd_sessions = dict(cmd_sessions)
    mocker.patch.object(send_cmd, 'OpenMCTAPIClient', return_value=client)
    return client


class TestMain:
    def test_lib_missing_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        mocker.patch.object(send_cmd, 'OpenMCTAPIClient', None)

        with pytest.raises(SystemExit) as excinfo:
            send_cmd.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        mocker.patch.object(send_cmd, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            send_cmd.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_get_command_sessions_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker, {'ops/flight/datapath1': 1})
        client.get_command_sessions.side_effect = send_cmd.IngeniumOpenMCTError('proxy down')

        with pytest.raises(SystemExit) as excinfo:
            send_cmd.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'Failed to list command sessions' in output['output_summary']
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_unbound_datapath_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input(datapath='ops/flight/datapath1'))
        make_client(mocker, {'ops/flight/datapath2': 1})

        with pytest.raises(SystemExit) as excinfo:
            send_cmd.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'ops/flight/datapath1' in output['output_summary']
        assert 'ops/flight/datapath2' in output['output_summary']
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_bound_datapath_proceeds_to_step_logic(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker, {'ops/flight/datapath1': 7})

        with pytest.raises(SystemExit):
            send_cmd.main()

        client.get_command_sessions.assert_called_once()
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'stub' in output['output_summary']
