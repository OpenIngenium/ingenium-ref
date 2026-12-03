"""
Tests for steps/openmct/wait_verify_channel/wait_verify_channel.py

`main()` reads/writes files via ing_lib.steps helpers and drives
verify_wait_telemetry against an OpenMCTAPIClient; those dependencies are
mocked here so tests focus on input parsing, the script-level datapath gate,
and mapping poll snapshots onto entry outputs and published channel state.
"""
import copy

import pytest

import wait_verify_channel

DATAPATH = 'ops/flight/datapath1'


def make_input(entries, datapath=DATAPATH, verify_wait='VERIFY', states=None):
    input_dict = {
        'inputs': {
            'datapath': datapath,
            'start_time': '2026-08-17T22:00:00Z',
            'timeout': 60,
            'lookback': 10,
            'verify_wait': verify_wait,
        },
        'entries': entries,
    }
    if states is not None:
        input_dict['states'] = states
    return input_dict


def make_entry(channel_id='E-0001', channel_name='E-0001,BUS_VOLTAGE',
               dn_eu='EU', verify_on='VALUE',
               verification_condition='EQUAL,28.5,,'):
    return {
        'entry_inputs': {
            'channel_id': channel_id,
            'channel_name': channel_name,
            'dn_eu': dn_eu,
            'verify_on': verify_on,
            'verification_condition': verification_condition,
        },
    }


def make_telem_details(channel_id='E-0001'):
    """A channel object as produced by channel_sample_to_telemetry."""
    return {
        'channel_id': channel_id,
        'time': '2026-229T22:00:10.000',
        'raw_value': '1',
        'eng_value': '29.5',
        'dn': '1',
        'eu': '29.5',
        'ert': '2026-229T22:00:10.000',
        'scet': '2026-229T10:00:05.000',
        'sclk': '123456789',
        'lst': 'Sol-1234',
        'record_type': 'realtime',
        'dn_alarm_state': 'NONE',
        'eu_alarm_state': 'YELLOW',
        'module': 'test_module',
        'realtime': 'true',
        'dss_id': '25',
        'is_stale': 0,
    }


def make_predict_result(telem_uuid='E-0001', status='PASS',
                        actual_value='29.5', telem_details=None):
    if telem_details is None:
        telem_details = make_telem_details(telem_uuid)
    return {
        'telem_uuid': telem_uuid,
        'predict': {},
        'actual_value': actual_value,
        'verification_status': status,
        'data_present': bool(telem_details),
        'telem_details': telem_details,
    }


def make_snapshot(predict_results):
    """A verify_wait_telemetry terminal snapshot for the given results."""
    return {
        'query_matches_predict': all(
            r['verification_status'] == 'PASS' for r in predict_results),
        'predict_results': predict_results,
        'telemetry': {},
        'query_complete': True,
        'query_timeout': False,
        'predict_complete': [True] * len(predict_results),
    }


@pytest.fixture(autouse=True)
def mock_io(mocker):
    """Mock the file I/O helpers used by main() so no real files are touched."""
    mocker.patch.object(wait_verify_channel, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(wait_verify_channel, 'write_output_file')
    return write_mock


def set_input(mocker, input_dict):
    mocker.patch.object(wait_verify_channel, 'read_input_file',
                        return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, downlink_sessions=None):
    client = mocker.Mock()
    client.downlink_sessions = dict(
        downlink_sessions if downlink_sessions is not None else {DATAPATH: 7})
    mocker.patch.object(wait_verify_channel, 'OpenMCTAPIClient',
                        return_value=client)
    return client


def patch_query(mocker, snapshots):
    """Mock the query plumbing; returns the verify_wait_telemetry mock."""
    query_func_mock = mocker.patch.object(
        wait_verify_channel, 'openmct_telemetry_query_func',
        return_value=mocker.Mock())
    vwt_mock = mocker.patch.object(
        wait_verify_channel, 'verify_wait_telemetry',
        return_value=iter(snapshots))
    return query_func_mock, vwt_mock


class TestDatapathGating:
    def test_lib_missing_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        mocker.patch.object(wait_verify_channel, 'OpenMCTAPIClient', None)

        with pytest.raises(SystemExit) as excinfo:
            wait_verify_channel.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        mocker.patch.object(wait_verify_channel, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            wait_verify_channel.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_get_downlink_sessions_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        client = make_client(mocker)
        client.get_downlink_sessions.side_effect = (
            wait_verify_channel.IngeniumOpenMCTError('proxy down'))

        with pytest.raises(SystemExit) as excinfo:
            wait_verify_channel.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'Failed to list downlink sessions' in output['output_summary']
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    @pytest.mark.parametrize('datapath', ['ops/flight/datapath_bad', None])
    def test_unbound_datapath_aborts(self, mocker, mock_io, datapath):
        set_input(mocker, make_input([make_entry()], datapath=datapath))
        make_client(mocker, {DATAPATH: 7, 'ops/flight/datapath2': 8})

        with pytest.raises(SystemExit) as excinfo:
            wait_verify_channel.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        # The offending datapath and the available ones are identified
        assert repr(datapath) in output['output_summary']
        assert DATAPATH in output['output_summary']
        # Entries stay PENDING; the failure is reported at the script level
        assert all(e['verification_status'] == 'PENDING'
                   for e in output['entries'])


class TestQueryConstruction:
    def test_invalid_verification_condition_aborts(self, mocker, mock_io):
        set_input(mocker, make_input(
            [make_entry(verification_condition='EQUAL 28.5')]))
        make_client(mocker)

        with pytest.raises(SystemExit) as excinfo:
            wait_verify_channel.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'query construction failed' in output['output_summary'].lower()
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_missing_channel_id_and_name_aborts(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry(channel_id='', channel_name='')]))
        make_client(mocker)

        with pytest.raises(SystemExit) as excinfo:
            wait_verify_channel.main()

        assert excinfo.value.code == -1
        assert 'entry 0' in last_output_dict(mock_io)['output_summary']

    def test_verify_wait_injected_into_predicts(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()], verify_wait='WAIT'))
        make_client(mocker)
        _, vwt_mock = patch_query(
            mocker, [make_snapshot([make_predict_result()])])

        wait_verify_channel.main()

        query = vwt_mock.call_args[0][0]
        assert query[0]['verify_wait'] == 'WAIT'
        assert query[0]['telem_uuid'] == 'E-0001'

    def test_channel_name_fallback_resolves_id(self, mocker, mock_io):
        entry = make_entry(channel_id='', channel_name='E-0009,PACKET_TEMP')
        set_input(mocker, make_input([entry]))
        make_client(mocker)
        _, vwt_mock = patch_query(
            mocker, [make_snapshot([
                make_predict_result('E-0009',
                                    telem_details=make_telem_details('E-0009'))])])

        wait_verify_channel.main()

        assert vwt_mock.call_args[0][0][0]['telem_uuid'] == 'E-0009'

    def test_change_verify_on_uses_prior_value(self, mocker, mock_io):
        entry = make_entry(verify_on='CHANGE')
        set_input(mocker, make_input(
            [entry], states={'channel_variables': {'E-0001': '20.0'}}))
        make_client(mocker)
        _, vwt_mock = patch_query(
            mocker, [make_snapshot([make_predict_result()])])

        wait_verify_channel.main()

        assert vwt_mock.call_args[0][0][0]['prior_value'] == '20.0'

    def test_value_verify_on_has_no_prior_value(self, mocker, mock_io):
        set_input(mocker, make_input(
            [make_entry(verify_on='VALUE')],
            states={'channel_variables': {'E-0001': '20.0'}}))
        make_client(mocker)
        _, vwt_mock = patch_query(
            mocker, [make_snapshot([make_predict_result()])])

        wait_verify_channel.main()

        assert 'prior_value' not in vwt_mock.call_args[0][0][0]


class TestVerification:
    def test_pass_snapshot_populates_entry_outputs(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        client = make_client(mocker)
        query_func_mock, _ = patch_query(
            mocker, [make_snapshot([make_predict_result()])])

        wait_verify_channel.main()

        query_func_mock.assert_called_once_with(client, data_path=DATAPATH)
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs'] == {
            'measured_value': '29.5',
            'actual_value': '29.5',
            'telem_time': '2026-229T22:00:10.000',
            'channel_id': 'E-0001',
            'dn': '1',
            'eu': '29.5',
            'ert': '2026-229T22:00:10.000',
            'scet': '2026-229T10:00:05.000',
            'sclk': '123456789',
            'lst': 'Sol-1234',
            'record_type': 'realtime',
            'dn_alarm_state': 'NONE',
            'eu_alarm_state': 'YELLOW',
            'module': 'test_module',
            'realtime': 'true',
            'dss_id': '25',
            'is_stale': 0,
        }
        assert output['states']['channel_variables'] == {'E-0001': '29.5'}

    def test_dn_entry_measures_raw_value(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry(dn_eu='DN')]))
        make_client(mocker)
        patch_query(mocker, [make_snapshot([make_predict_result()])])

        wait_verify_channel.main()

        outputs = last_output_dict(mock_io)['entries'][0]['entry_outputs']
        assert outputs['measured_value'] == '1'

    def test_fail_result_marks_entry_and_script_fail(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker)
        patch_query(mocker, [make_snapshot([make_predict_result(
            status='FAIL', actual_value='10.0')])])

        wait_verify_channel.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'FAIL'
        assert output['entries'][0]['verification_status'] == 'FAIL'

    def test_channels_without_values_publish_no_state(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker)
        patch_query(mocker, [make_snapshot([make_predict_result(
            status='FAIL', actual_value=None, telem_details={})])])

        wait_verify_channel.main()

        output = last_output_dict(mock_io)
        assert output['states']['channel_variables'] == {}
        assert output['entries'][0]['entry_outputs']['channel_id'] == 'E-0001'

    def test_per_poll_snapshots_write_progress(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker)
        pending = make_predict_result(status='PENDING', actual_value=None,
                                      telem_details={})
        patch_query(mocker, [
            make_snapshot([pending]),
            make_snapshot([make_predict_result()]),
        ])
        # Deepcopy each write: the mock otherwise holds references to the same
        # output_dict mutated by later polls
        writes = []
        mock_io.side_effect = lambda d, p: writes.append(copy.deepcopy(d))

        wait_verify_channel.main()

        # Initial write + one per snapshot + final write
        assert len(writes) == 4
        assert writes[1]['entries'][0]['verification_status'] == 'PENDING'
        assert writes[1]['custom_script_status'] == 'PENDING'
        assert writes[2]['entries'][0]['verification_status'] == 'PASS'
        assert writes[3]['custom_script_status'] == 'PASS'

    def test_query_error_marks_entries_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker)
        mocker.patch.object(wait_verify_channel, 'openmct_telemetry_query_func',
                            return_value=mocker.Mock())
        mocker.patch.object(
            wait_verify_channel, 'verify_wait_telemetry',
            side_effect=wait_verify_channel.IngeniumOpenMCTError('query failed'))

        with pytest.raises(SystemExit) as excinfo:
            wait_verify_channel.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_empty_entries_passes_without_query(self, mocker, mock_io):
        set_input(mocker, make_input([]))
        make_client(mocker)
        query_func_mock, vwt_mock = patch_query(mocker, [])

        wait_verify_channel.main()

        vwt_mock.assert_not_called()
        query_func_mock.assert_not_called()
        assert last_output_dict(mock_io)['custom_script_status'] == 'PASS'
