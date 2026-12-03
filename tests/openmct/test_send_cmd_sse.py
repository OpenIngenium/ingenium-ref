"""
Tests for steps/openmct/send_cmd_sse/send_cmd_sse.py

`main()` reads/writes files via ing_lib.steps helpers and drives an
OpenMCTAPIClient; those dependencies are mocked here so tests focus on the
step's datapath gating, simulator dispatch, and inter-entry command_delay.
"""
import pytest

import send_cmd_sse


DATAPATH = 'ops/sim/datapath1'
DISPATCH = {'commandId': 'cmd-abc', 'requested': 'SIM__CMD with ARG 1',
            'dispatchTime': '2026-307T12:00:00.000'}


def make_input(datapath=DATAPATH, entries=None):
    if entries is None:
        entries = [make_entry()]
    return {'inputs': {'datapath': datapath}, 'entries': entries}


def make_entry(command_string='SIM__CMD with ARG 1', command_delay=0):
    return {
        'entry_inputs': {
            'command_string': command_string,
            'command_delay': command_delay,
        },
    }


@pytest.fixture(autouse=True)
def mock_io(mocker):
    """Mock the file I/O helpers used by main() so no real files are touched."""
    mocker.patch.object(send_cmd_sse, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(send_cmd_sse, 'write_output_file')
    return write_mock


@pytest.fixture(autouse=True)
def mock_sleep(mocker):
    """Keep command_delay sleeps out of tests."""
    return mocker.patch('time.sleep')


def set_input(mocker, input_dict):
    mocker.patch.object(send_cmd_sse, 'read_input_file', return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, cmd_sessions=None):
    client = mocker.Mock()
    client.cmd_sessions = dict(cmd_sessions or {DATAPATH: 7})
    client.send_sim_command_dp.return_value = DISPATCH
    mocker.patch.object(send_cmd_sse, 'OpenMCTAPIClient', return_value=client)
    return client


class TestDatapathGating:
    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        mocker.patch.object(send_cmd_sse, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            send_cmd_sse.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_get_command_sessions_failure_exits_with_error(
            self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.get_command_sessions.side_effect = \
            send_cmd_sse.IngeniumOpenMCTError('proxy down')

        with pytest.raises(SystemExit) as excinfo:
            send_cmd_sse.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'Failed to list command sessions' in output['output_summary']

    def test_unbound_datapath_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        make_client(mocker, cmd_sessions={'ops/sim/datapath2': 1})

        with pytest.raises(SystemExit) as excinfo:
            send_cmd_sse.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert DATAPATH in output['output_summary']
        assert 'ops/sim/datapath2' in output['output_summary']


class TestDispatch:
    def test_entry_dispatches_and_passes(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)

        send_cmd_sse.main()

        client.send_sim_command_dp.assert_called_once_with(
            DATAPATH, 'SIM__CMD with ARG 1')
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['cmd_status'] == 'success'
        assert entry['entry_outputs']['command_id'] == 'cmd-abc'
        assert entry['entry_outputs']['requested'] == 'SIM__CMD with ARG 1'
        assert entry['entry_outputs']['timestamp'] == '2026-307T12:00:00.000'

    def test_request_error_marks_entry_fail(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.send_sim_command_dp.side_effect = \
            send_cmd_sse.OpenMCTRequestError('bad stem', status_code=400)

        send_cmd_sse.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'FAIL'
        assert entry['entry_outputs']['cmd_status'] == 'fail'
        assert last_output_dict(mock_io)['custom_script_status'] == 'FAIL'

    def test_connection_error_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.send_sim_command_dp.side_effect = \
            send_cmd_sse.IngeniumOpenMCTError('connection lost')

        send_cmd_sse.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'ERROR'
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_missing_command_string_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[make_entry(command_string='')]))
        client = make_client(mocker)

        send_cmd_sse.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.send_sim_command_dp.assert_not_called()

    def test_continues_after_failed_entry(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(command_string=''), make_entry()]))
        make_client(mocker)

        send_cmd_sse.main()

        output = last_output_dict(mock_io)
        assert output['entries'][0]['verification_status'] == 'ERROR'
        assert output['entries'][1]['verification_status'] == 'PASS'
        assert output['custom_script_status'] == 'ERROR'


class TestCommandDelay:
    def test_delay_between_entries_not_after_last(
            self, mocker, mock_io, mock_sleep):
        set_input(mocker, make_input(entries=[
            make_entry(command_delay=2.5),
            make_entry(command_delay=1.5),
            make_entry()]))
        make_client(mocker)

        send_cmd_sse.main()

        assert mock_sleep.call_count == 2
        mock_sleep.assert_any_call(2.5)
        mock_sleep.assert_any_call(1.5)

    def test_missing_delay_defaults_to_zero(
            self, mocker, mock_io, mock_sleep):
        entries = [make_entry(), make_entry()]
        del entries[0]['entry_inputs']['command_delay']
        set_input(mocker, make_input(entries=entries))
        make_client(mocker)

        send_cmd_sse.main()

        mock_sleep.assert_not_called()

    def test_invalid_delay_defaults_to_zero(
            self, mocker, mock_io, mock_sleep):
        set_input(mocker, make_input(entries=[
            make_entry(command_delay='nope'), make_entry()]))
        make_client(mocker)

        send_cmd_sse.main()

        mock_sleep.assert_not_called()
