"""
Tests for steps/openmct/send_cmd/send_cmd.py

`main()` reads/writes files via ing_lib.steps helpers and drives an
OpenMCTAPIClient; those dependencies are mocked here so tests focus on the
step's datapath gating, dispatch routing, verify_receipt flow, and
inter-entry command_delay.
"""
import pytest

import send_cmd


DATAPATH = 'ops/flight/datapath1'
DISPATCH = {'commandId': 'cmd-abc', 'requested': 'STEM,"x"',
            'dispatchTime': '2026-307T12:00:00.000'}


def make_input(datapath=DATAPATH, entries=None):
    if entries is None:
        entries = [make_entry()]
    return {'inputs': {'datapath': datapath}, 'entries': entries}


def make_entry(command_type='FSW', command_string='STEM,"x"',
               verify_receipt=False, verify_timeout=30, command_delay=0):
    return {
        'entry_inputs': {
            'command_type': command_type,
            'command_string': command_string,
            'verify_receipt': verify_receipt,
            'verify_timeout': verify_timeout,
            'command_delay': command_delay,
        },
    }


def make_snapshot(verification_status, actual_value=None, raw_value=None):
    """A verify_wait_telemetry terminal snapshot for one predict."""
    return {
        'predict_results': [{
            'verification_status': verification_status,
            'actual_value': actual_value,
            'telem_details': {'raw_value': raw_value},
            'predict': {},
        }],
        'query_complete': True,
    }


@pytest.fixture(autouse=True)
def mock_io(mocker):
    """Mock the file I/O helpers used by main() so no real files are touched."""
    mocker.patch.object(send_cmd, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(send_cmd, 'write_output_file')
    return write_mock


@pytest.fixture(autouse=True)
def mock_sleep(mocker):
    """Keep TELEMETRY_POLL_INTERVAL/command_delay sleeps out of tests."""
    return mocker.patch('time.sleep')


def set_input(mocker, input_dict):
    mocker.patch.object(send_cmd, 'read_input_file', return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, cmd_sessions=None, downlink_sessions=None):
    client = mocker.Mock()
    client.cmd_sessions = dict(cmd_sessions or {DATAPATH: 7})
    client.downlink_sessions = dict(downlink_sessions or {})
    client.send_fsw_command_dp.return_value = DISPATCH
    client.send_hw_command_dp.return_value = DISPATCH
    mocker.patch.object(send_cmd, 'OpenMCTAPIClient', return_value=client)
    return client


def make_verifying_client(mocker, monkeypatch,
                          cmd_count_channel='CMD_COUNT-0001',
                          baseline='5', final='6',
                          final_status='PASS'):
    """Client + env + mocked verify_wait_telemetry for verify_receipt tests."""
    client = make_client(mocker, downlink_sessions={DATAPATH: 9})
    monkeypatch.setenv(send_cmd.FSW_CMD_COUNT_CHANNEL_ENV, cmd_count_channel)
    monkeypatch.setenv(send_cmd.HW_CMD_COUNT_CHANNEL_ENV, cmd_count_channel)
    mocker.patch.object(send_cmd, 'openmct_telemetry_query_func',
                        return_value=mocker.Mock())
    snapshots = [
        iter([make_snapshot('PASS', actual_value=baseline,
                            raw_value=baseline)]),
        iter([make_snapshot(final_status, actual_value='1',
                            raw_value=final)]),
    ]
    vwt = mocker.patch.object(send_cmd, 'verify_wait_telemetry',
                              side_effect=snapshots)
    return client, vwt


class TestDatapathGating:
    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        mocker.patch.object(send_cmd, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            send_cmd.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_get_command_sessions_failure_exits_with_error(
            self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.get_command_sessions.side_effect = \
            send_cmd.IngeniumOpenMCTError('proxy down')

        with pytest.raises(SystemExit) as excinfo:
            send_cmd.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'Failed to list command sessions' in output['output_summary']

    def test_unbound_datapath_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        make_client(mocker, cmd_sessions={'ops/flight/datapath2': 1})

        with pytest.raises(SystemExit) as excinfo:
            send_cmd.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert DATAPATH in output['output_summary']
        assert 'ops/flight/datapath2' in output['output_summary']

    def test_verify_without_downlink_binding_exits_with_error(
            self, mocker, mock_io, monkeypatch):
        set_input(mocker, make_input(entries=[make_entry(verify_receipt=True)]))
        make_client(mocker)  # downlink_sessions empty
        monkeypatch.setenv(send_cmd.FSW_CMD_COUNT_CHANNEL_ENV, 'CMD_COUNT-1')

        with pytest.raises(SystemExit) as excinfo:
            send_cmd.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'downlink' in output['output_summary']


class TestDispatch:
    def test_fsw_entry_dispatches_and_passes(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)

        send_cmd.main()

        client.send_fsw_command_dp.assert_called_once_with(DATAPATH, 'STEM,"x"')
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['cmd_status'] == 'success'
        assert entry['entry_outputs']['command_id'] == 'cmd-abc'
        assert entry['entry_outputs']['requested'] == 'STEM,"x"'
        assert entry['entry_outputs']['timestamp'] == '2026-307T12:00:00.000'

    def test_hw_entry_dispatches_verbatim(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(command_type='HW', command_string='HW_STEM,1')]))
        client = make_client(mocker)

        send_cmd.main()

        client.send_hw_command_dp.assert_called_once_with(
            DATAPATH, 'HW_STEM,1')
        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'PASS'

    def test_request_error_marks_entry_fail(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.send_fsw_command_dp.side_effect = \
            send_cmd.OpenMCTRequestError('bad stem', status_code=400)

        send_cmd.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'FAIL'
        assert entry['entry_outputs']['cmd_status'] == 'fail'
        assert last_output_dict(mock_io)['custom_script_status'] == 'FAIL'

    def test_connection_error_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.send_fsw_command_dp.side_effect = \
            send_cmd.IngeniumOpenMCTError('connection lost')

        send_cmd.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'ERROR'
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_invalid_command_type_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(command_type='BOGUS')]))
        client = make_client(mocker)

        send_cmd.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'ERROR'
        client.send_fsw_command_dp.assert_not_called()
        client.send_hw_command_dp.assert_not_called()

    def test_missing_command_string_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[make_entry(command_string='')]))
        client = make_client(mocker)

        send_cmd.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.send_fsw_command_dp.assert_not_called()

    def test_continues_after_failed_entry(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(command_type='BOGUS'), make_entry()]))
        make_client(mocker)

        send_cmd.main()

        output = last_output_dict(mock_io)
        assert output['entries'][0]['verification_status'] == 'ERROR'
        assert output['entries'][1]['verification_status'] == 'PASS'
        assert output['custom_script_status'] == 'ERROR'


class TestVerifyReceipt:
    def test_verified_increment_passes(self, mocker, mock_io, monkeypatch):
        set_input(mocker, make_input(entries=[
            make_entry(verify_receipt=True, verify_timeout=30)]))
        client, vwt = make_verifying_client(mocker, monkeypatch)

        send_cmd.main()

        assert vwt.call_count == 2
        baseline_predict = vwt.call_args_list[0][0][0][0]
        assert baseline_predict['verification_condition'] == 'RECORD'
        assert baseline_predict['verify_wait'] == 'VERIFY'
        assert baseline_predict['dn_eu'] == 'DN'
        wait_predict = vwt.call_args_list[1][0][0][0]
        assert wait_predict['verification_condition'] == 'EQUAL'
        assert wait_predict['verification_values'] == ['1']
        assert wait_predict['prior_value'] == 5.0
        # Wait query starts at dispatch time and runs for verify_timeout
        assert vwt.call_args_list[1][1]['timeout'] == 30

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['cmd_status'] == 'success'
        assert entry['entry_outputs']['cmd_count'] == '6'

    def test_verify_timeout_marks_entry_fail(
            self, mocker, mock_io, monkeypatch):
        set_input(mocker, make_input(entries=[
            make_entry(verify_receipt=True)]))
        make_verifying_client(mocker, monkeypatch, final_status='FAIL',
                              final='5')

        send_cmd.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'FAIL'
        assert entry['entry_outputs']['cmd_count'] == '5'
        assert last_output_dict(mock_io)['custom_script_status'] == 'FAIL'

    def test_missing_count_channel_env_marks_entry_error(
            self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(verify_receipt=True)]))
        client = make_client(mocker, downlink_sessions={DATAPATH: 9})

        send_cmd.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'ERROR'
        client.send_fsw_command_dp.assert_not_called()

    def test_baseline_failure_skips_dispatch(
            self, mocker, mock_io, monkeypatch):
        set_input(mocker, make_input(entries=[
            make_entry(verify_receipt=True)]))
        client = make_client(mocker, downlink_sessions={DATAPATH: 9})
        monkeypatch.setenv(send_cmd.FSW_CMD_COUNT_CHANNEL_ENV, 'CMD_COUNT-1')
        mocker.patch.object(send_cmd, 'openmct_telemetry_query_func',
                            return_value=mocker.Mock())
        mocker.patch.object(
            send_cmd, 'verify_wait_telemetry',
            return_value=iter([make_snapshot('FAIL')]))

        send_cmd.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'FAIL'
        client.send_fsw_command_dp.assert_not_called()


class TestCommandDelay:
    def test_delay_between_entries_not_after_last(
            self, mocker, mock_io, mock_sleep):
        set_input(mocker, make_input(entries=[
            make_entry(command_delay=2.5),
            make_entry(command_delay=1.5),
            make_entry()]))
        make_client(mocker)

        send_cmd.main()

        assert mock_sleep.call_count == 2
        mock_sleep.assert_any_call(2.5)
        mock_sleep.assert_any_call(1.5)

    def test_missing_delay_defaults_to_zero(
            self, mocker, mock_io, mock_sleep):
        entries = [make_entry(), make_entry()]
        del entries[0]['entry_inputs']['command_delay']
        set_input(mocker, make_input(entries=entries))
        make_client(mocker)

        send_cmd.main()

        mock_sleep.assert_not_called()

    def test_invalid_delay_defaults_to_zero(
            self, mocker, mock_io, mock_sleep):
        set_input(mocker, make_input(entries=[
            make_entry(command_delay='nope'), make_entry()]))
        make_client(mocker)

        send_cmd.main()

        mock_sleep.assert_not_called()
