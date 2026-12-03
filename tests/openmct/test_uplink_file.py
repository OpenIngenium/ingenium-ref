"""
Tests for steps/openmct/uplink_file/uplink_file.py

`main()` reads/writes files via ing_lib.steps helpers and drives an
OpenMCTAPIClient; those dependencies are mocked here so tests focus on the
step's datapath gating, uplink dispatch, and verify_receipt flow.
"""
import pytest

import uplink_file


DATAPATH = 'ops/flight/datapath1'
DISPATCH = {'commandId': 'cmd-abc', 'requested': 'FILE_UPLINK',
            'dispatchTime': '2026-307T12:00:00.000'}


def make_input(datapath=DATAPATH, entries=None):
    if entries is None:
        entries = [make_entry()]
    return {'inputs': {'datapath': datapath}, 'entries': entries}


def make_entry(source_file_path='/home/user/ptable_01.tbl',
               target_file_path='/cf/upload/ptable_01.tbl', file_type=8,
               overwrite=False, target=None, verify_receipt=False,
               verify_timeout=30):
    entry_inputs = {
        'source_file_path': source_file_path,
        'target_file_path': target_file_path,
        'file_type': file_type,
        'overwrite': overwrite,
        'verify_receipt': verify_receipt,
        'verify_timeout': verify_timeout,
    }
    if target is not None:
        entry_inputs['target'] = target
    return {'entry_inputs': entry_inputs}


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
    mocker.patch.object(uplink_file, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(uplink_file, 'write_output_file')
    return write_mock


def set_input(mocker, input_dict):
    mocker.patch.object(uplink_file, 'read_input_file', return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, cmd_sessions=None, downlink_sessions=None):
    client = mocker.Mock()
    client.cmd_sessions = dict(cmd_sessions or {DATAPATH: 7})
    client.downlink_sessions = dict(downlink_sessions or {})
    client.uplink_file_dp.return_value = DISPATCH
    mocker.patch.object(uplink_file, 'OpenMCTAPIClient', return_value=client)
    return client


def make_verifying_client(mocker, monkeypatch,
                          count_channel='FILES_RCVD-0001',
                          baseline='5', final='6',
                          final_status='PASS'):
    """Client + env + mocked verify_wait_telemetry for verify_receipt tests."""
    client = make_client(mocker, downlink_sessions={DATAPATH: 9})
    monkeypatch.setenv(uplink_file.FILES_RECEIVED_CHANNEL_ENV, count_channel)
    mocker.patch.object(uplink_file, 'openmct_telemetry_query_func',
                        return_value=mocker.Mock())
    snapshots = [
        iter([make_snapshot('PASS', actual_value=baseline,
                            raw_value=baseline)]),
        iter([make_snapshot(final_status, actual_value='1',
                            raw_value=final)]),
    ]
    vwt = mocker.patch.object(uplink_file, 'verify_wait_telemetry',
                              side_effect=snapshots)
    return client, vwt


class TestDatapathGating:
    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        mocker.patch.object(uplink_file, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            uplink_file.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_get_command_sessions_failure_exits_with_error(
            self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.get_command_sessions.side_effect = \
            uplink_file.IngeniumOpenMCTError('proxy down')

        with pytest.raises(SystemExit) as excinfo:
            uplink_file.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'Failed to list command sessions' in output['output_summary']

    def test_unbound_datapath_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input(datapath=DATAPATH))
        make_client(mocker, cmd_sessions={'ops/flight/datapath2': 1})

        with pytest.raises(SystemExit) as excinfo:
            uplink_file.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert DATAPATH in output['output_summary']
        assert 'ops/flight/datapath2' in output['output_summary']

    def test_verify_without_downlink_binding_exits_with_error(
            self, mocker, mock_io, monkeypatch):
        set_input(mocker, make_input(entries=[make_entry(verify_receipt=True)]))
        make_client(mocker)  # downlink_sessions empty
        monkeypatch.setenv(uplink_file.FILES_RECEIVED_CHANNEL_ENV, 'FILES-1')

        with pytest.raises(SystemExit) as excinfo:
            uplink_file.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'downlink' in output['output_summary']


class TestDispatch:
    def test_entry_uplinks_and_passes(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)

        uplink_file.main()

        client.uplink_file_dp.assert_called_once_with(
            DATAPATH, '/home/user/ptable_01.tbl',
            '/cf/upload/ptable_01.tbl', 8, overwrite=False, target=None)
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['uplink_status'] == 'success'
        assert entry['entry_outputs']['command_id'] == 'cmd-abc'
        assert entry['entry_outputs']['requested'] == 'FILE_UPLINK'
        assert entry['entry_outputs']['timestamp'] == '2026-307T12:00:00.000'

    def test_overwrite_and_target_passed_through(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(overwrite=True, target='AB')]))
        client = make_client(mocker)

        uplink_file.main()

        client.uplink_file_dp.assert_called_once_with(
            DATAPATH, '/home/user/ptable_01.tbl',
            '/cf/upload/ptable_01.tbl', 8, overwrite=True, target='AB')

    def test_request_error_marks_entry_fail(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.uplink_file_dp.side_effect = \
            uplink_file.OpenMCTRequestError('bad file type', status_code=400)

        uplink_file.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'FAIL'
        assert entry['entry_outputs']['uplink_status'] == 'fail'
        assert last_output_dict(mock_io)['custom_script_status'] == 'FAIL'

    def test_connection_error_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input())
        client = make_client(mocker)
        client.uplink_file_dp.side_effect = \
            uplink_file.IngeniumOpenMCTError('connection lost')

        uplink_file.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'ERROR'
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_missing_source_file_path_marks_entry_error(
            self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(source_file_path='')]))
        client = make_client(mocker)

        uplink_file.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.uplink_file_dp.assert_not_called()

    def test_missing_target_file_path_marks_entry_error(
            self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(target_file_path='')]))
        client = make_client(mocker)

        uplink_file.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.uplink_file_dp.assert_not_called()

    def test_invalid_file_type_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[make_entry(file_type='abc')]))
        client = make_client(mocker)

        uplink_file.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.uplink_file_dp.assert_not_called()

    def test_invalid_target_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[make_entry(target='Z')]))
        client = make_client(mocker)

        uplink_file.main()

        assert last_output_dict(mock_io)['entries'][0][
            'verification_status'] == 'ERROR'
        client.uplink_file_dp.assert_not_called()

    def test_continues_after_failed_entry(self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(file_type='abc'), make_entry()]))
        make_client(mocker)

        uplink_file.main()

        output = last_output_dict(mock_io)
        assert output['entries'][0]['verification_status'] == 'ERROR'
        assert output['entries'][1]['verification_status'] == 'PASS'
        assert output['custom_script_status'] == 'ERROR'


class TestVerifyReceipt:
    def test_verified_increment_passes(self, mocker, mock_io, monkeypatch):
        set_input(mocker, make_input(entries=[
            make_entry(verify_receipt=True, verify_timeout=30)]))
        client, vwt = make_verifying_client(mocker, monkeypatch)

        uplink_file.main()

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
        assert entry['entry_outputs']['uplink_status'] == 'success'
        assert entry['entry_outputs']['file_count'] == '6'

    def test_verify_timeout_marks_entry_fail(
            self, mocker, mock_io, monkeypatch):
        set_input(mocker, make_input(entries=[
            make_entry(verify_receipt=True)]))
        make_verifying_client(mocker, monkeypatch, final_status='FAIL',
                              final='5')

        uplink_file.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'FAIL'
        assert entry['entry_outputs']['file_count'] == '5'
        assert last_output_dict(mock_io)['custom_script_status'] == 'FAIL'

    def test_missing_count_channel_env_marks_entry_error(
            self, mocker, mock_io):
        set_input(mocker, make_input(entries=[
            make_entry(verify_receipt=True)]))
        client = make_client(mocker, downlink_sessions={DATAPATH: 9})

        uplink_file.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'ERROR'
        client.uplink_file_dp.assert_not_called()

    def test_baseline_failure_skips_dispatch(
            self, mocker, mock_io, monkeypatch):
        set_input(mocker, make_input(entries=[
            make_entry(verify_receipt=True)]))
        client = make_client(mocker, downlink_sessions={DATAPATH: 9})
        monkeypatch.setenv(uplink_file.FILES_RECEIVED_CHANNEL_ENV, 'FILES-1')
        mocker.patch.object(uplink_file, 'openmct_telemetry_query_func',
                            return_value=mocker.Mock())
        mocker.patch.object(
            uplink_file, 'verify_wait_telemetry',
            return_value=iter([make_snapshot('FAIL')]))

        uplink_file.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'FAIL'
        client.uplink_file_dp.assert_not_called()
