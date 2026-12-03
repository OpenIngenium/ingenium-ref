"""
Tests for steps/openmct/wait_evr/wait_evr.py

`main()` reads/writes files via ing_lib.steps helpers and drives
verify_wait_evr against an OpenMCTAPIClient, once per entry; those
dependencies are mocked here so tests focus on input parsing, the per-entry
datapath gate, and mapping poll snapshots onto entry outputs.
"""
import copy

import pytest

import wait_evr

DATAPATH = 'ops/flight/datapath1'


def make_input(entries):
    return {
        'inputs': {'start_time': '2026-08-17T22:00:00Z', 'timeout': 60,
                   'lookback': 10},
        'entries': entries,
    }


def make_entry(datapath=DATAPATH, evr_level='ACTIVITY_LO', evr_id='42',
               evr_name='ELEC_001_INIT', message_filter='init complete',
               verification_condition='EXISTS'):
    return {
        'entry_inputs': {
            'datapath': datapath,
            'evr_level': evr_level,
            'evr_id': evr_id,
            'evr_name': evr_name,
            'message_filter': message_filter,
            'verification_condition': verification_condition,
        },
    }


def make_evr_details(name='ELEC_001_INIT'):
    """An EvrRecord as matched by openmct_evr_query_func."""
    return {
        'name': name,
        'evr_name': name,
        'module': 'ELEC',
        'level': 'ACTIVITY_LO',
        'message': 'init complete',
        'metadata_values': 'meta_vals',
        'metadata_keywords': 'meta_keys',
        'event_id': '42',
        'record_type': 'EVR',
        'ert': '2026-229T22:00:10.000',
        'scet': '2026-229T10:00:05.000',
        'sclk': '123456789',
        'lst': 'Sol-1234',
        'rct': '2026-229T22:00:12.000',
        'dss_id': 25,
        'realtime': 'true',
        'session_id': 7,
        'session_host': 'mpcs-host',
        'from_sse': 'false',
        'vcid': '0',
        'isStale': 0,
    }


def make_predict_result(status='PASS', evr_details=None):
    if evr_details is None:
        evr_details = make_evr_details()
    return {
        'predict': {},
        'verification_status': status,
        'data_present': bool(evr_details),
        'match_count': 1 if evr_details else 0,
        'evr_details': evr_details,
    }


def make_snapshot(predict_result):
    """A verify_wait_evr terminal snapshot for a single predict result."""
    return {
        'predict_result': predict_result,
        'evrs': [predict_result['evr_details']]
               if predict_result['evr_details'] else [],
        'complete': predict_result['verification_status'] != 'PENDING',
        'query_timeout': False,
    }


@pytest.fixture(autouse=True)
def mock_io(mocker):
    """Mock the file I/O helpers used by main() so no real files are touched."""
    mocker.patch.object(wait_evr, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(wait_evr, 'write_output_file')
    return write_mock


def set_input(mocker, input_dict):
    mocker.patch.object(wait_evr, 'read_input_file', return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, downlink_sessions):
    client = mocker.Mock()
    client.downlink_sessions = dict(downlink_sessions)
    mocker.patch.object(wait_evr, 'OpenMCTAPIClient', return_value=client)
    return client


def patch_query(mocker, snapshots):
    """Mock the query plumbing; returns the verify_wait_evr mock.

    `snapshots` is replayed for every entry (verify_wait_evr is called once
    per entry, and its return value is iterated). To script different
    results per entry, pass a list of per-entry snapshot lists.
    """
    query_func_mock = mocker.patch.object(
        wait_evr, 'openmct_evr_query_func', return_value=mocker.Mock())
    if snapshots and isinstance(snapshots[0], list):
        side_effect = [iter(per_entry) for per_entry in snapshots]
    else:
        side_effect = lambda *args, **kwargs: iter(snapshots)
    vwe_mock = mocker.patch.object(
        wait_evr, 'verify_wait_evr', side_effect=side_effect)
    return query_func_mock, vwe_mock


class TestDatapathGating:
    def test_lib_missing_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        mocker.patch.object(wait_evr, 'OpenMCTAPIClient', None)

        with pytest.raises(SystemExit) as excinfo:
            wait_evr.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        mocker.patch.object(wait_evr, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            wait_evr.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_get_downlink_sessions_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        client = make_client(mocker, {DATAPATH: 1})
        client.get_downlink_sessions.side_effect = wait_evr.IngeniumOpenMCTError('proxy down')

        with pytest.raises(SystemExit) as excinfo:
            wait_evr.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'Failed to list downlink sessions' in output['output_summary']
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_unbound_datapath_fails_step_and_identifies_entries(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry(DATAPATH),
            make_entry('ops/flight/datapath_bad'),
        ]))
        make_client(mocker, {DATAPATH: 1, 'ops/flight/datapath2': 2})

        with pytest.raises(SystemExit) as excinfo:
            wait_evr.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        # The offending entry is identified by index and datapath; the
        # available downlink data paths are listed.
        assert 'entry 1' in output['output_summary']
        assert 'ops/flight/datapath_bad' in output['output_summary']
        assert DATAPATH in output['output_summary']
        # Only the offending entry is flagged ERROR; the valid one stays PENDING
        assert output['entries'][0]['verification_status'] == 'PENDING'
        assert output['entries'][1]['verification_status'] == 'ERROR'


class TestQueryConstruction:
    def test_invalid_verification_condition_aborts(self, mocker, mock_io):
        set_input(mocker, make_input(
            [make_entry(verification_condition='RECORD')]))
        make_client(mocker, {DATAPATH: 7})

        with pytest.raises(SystemExit) as excinfo:
            wait_evr.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'query construction failed' in output['output_summary'].lower()
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_query_builds_one_predict_per_entry(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry(), make_entry(
            evr_level='WARNING_HI', evr_id=None, evr_name='PWR_BUS_UNDERVOLT',
            message_filter=None, verification_condition='DOES_NOT_EXIST')]))
        make_client(mocker, {DATAPATH: 7})
        _, vwe_mock = patch_query(mocker, [make_snapshot(
            make_predict_result())])

        wait_evr.main()

        # verify_wait_evr is called once per entry, in order, with that
        # entry's standalone predict as the first argument
        assert vwe_mock.call_count == 2
        query = [call[0][0] for call in vwe_mock.call_args_list]
        assert query[0]['names'] == 'ELEC_001_INIT'
        assert query[0]['levels'] == 'ACTIVITY_LO'
        assert query[0]['event_id'] == '42'
        assert query[0]['message_contains'] == 'init complete'
        assert query[0]['data_path'] == DATAPATH
        assert query[1]['names'] == 'PWR_BUS_UNDERVOLT'
        assert query[1]['verification_condition'] == 'DOES_NOT_EXIST'

    def test_id_name_evr_name_backfills_event_id(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry(evr_id=None, evr_name='99,ELEC_001_INIT')]))
        make_client(mocker, {DATAPATH: 7})
        _, vwe_mock = patch_query(mocker, [make_snapshot(make_predict_result())])

        wait_evr.main()

        predict = vwe_mock.call_args[0][0]
        assert predict['names'] == 'ELEC_001_INIT'
        assert predict['event_id'] == '99'

    def test_start_time_parsed_and_passed(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, {DATAPATH: 7})
        _, vwe_mock = patch_query(mocker, [make_snapshot(make_predict_result())])

        wait_evr.main()

        _, kwargs = vwe_mock.call_args
        assert kwargs['timeout'] == 60
        assert kwargs['lookback'] == 10
        assert kwargs['start_time'].year == 2026


class TestVerification:
    def test_pass_snapshot_populates_entry_outputs(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        client = make_client(mocker, {DATAPATH: 7})
        query_func_mock, _ = patch_query(
            mocker, [make_snapshot(make_predict_result())])

        wait_evr.main()

        query_func_mock.assert_called_once_with(client)
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs'] == {
            'name': 'ELEC_001_INIT',
            'evr_name': 'ELEC_001_INIT',
            'module': 'ELEC',
            'level': 'ACTIVITY_LO',
            'message': 'init complete',
            'metadata_values': 'meta_vals',
            'metadata_keywords': 'meta_keys',
            'event_id': '42',
            'record_type': 'EVR',
            'ert': '2026-229T22:00:10.000',
            'scet': '2026-229T10:00:05.000',
            'sclk': '123456789',
            'lst': 'Sol-1234',
            'rct': '2026-229T22:00:12.000',
            'dss_id': 25,
            'realtime': 'true',
            'session_id': 7,
            'session_host': 'mpcs-host',
            'from_sse': 'false',
            'vcid': '0',
            'is_stale': 0,
        }

    def test_fail_result_marks_entry_and_script_fail(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, {DATAPATH: 7})
        patch_query(mocker, [make_snapshot(make_predict_result(status='FAIL'))])

        wait_evr.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'FAIL'
        assert output['entries'][0]['verification_status'] == 'FAIL'

    def test_pending_result_leaves_outputs_empty(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, {DATAPATH: 7})
        patch_query(mocker, [make_snapshot(make_predict_result(
            status='PENDING', evr_details={}))])

        wait_evr.main()

        outputs = last_output_dict(mock_io)['entries'][0]['entry_outputs']
        assert outputs['name'] == ''
        assert outputs['is_stale'] == ''

    def test_per_poll_snapshots_write_progress(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, {DATAPATH: 7})
        pending = make_predict_result(status='PENDING', evr_details={})
        patch_query(mocker, [
            make_snapshot(pending),
            make_snapshot(make_predict_result()),
        ])
        # Deepcopy each write: the mock otherwise holds references to the same
        # output_dict mutated by later polls
        writes = []
        mock_io.side_effect = lambda d, p: writes.append(copy.deepcopy(d))

        wait_evr.main()

        # Initial write + one per snapshot + final write
        assert len(writes) == 4
        assert writes[1]['entries'][0]['verification_status'] == 'PENDING'
        assert writes[1]['custom_script_status'] == 'PENDING'
        assert writes[2]['entries'][0]['verification_status'] == 'PASS'
        assert writes[3]['custom_script_status'] == 'PASS'

    def test_query_error_marks_entry_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, {DATAPATH: 7})
        mocker.patch.object(wait_evr, 'openmct_evr_query_func',
                            return_value=mocker.Mock())
        mocker.patch.object(
            wait_evr, 'verify_wait_evr',
            side_effect=wait_evr.IngeniumOpenMCTError('query failed'))

        wait_evr.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert output['entries'][0]['verification_status'] == 'ERROR'

    def test_all_entries_polled_once_before_waits_complete(self, mocker, mock_io):
        # entry-0 stays PENDING across the first pass; entry-1's first poll
        # still runs (and resolves) before entry-0's wait is drained
        set_input(mocker, make_input([make_entry(), make_entry(
            evr_name='PWR_BUS_UNDERVOLT')]))
        make_client(mocker, {DATAPATH: 7})
        patch_query(mocker, [
            [make_snapshot(make_predict_result(
                status='PENDING', evr_details={})),
             make_snapshot(make_predict_result())],
            [make_snapshot(make_predict_result())],
        ])
        writes = []
        mock_io.side_effect = lambda d, p: writes.append(copy.deepcopy(d))

        wait_evr.main()

        # Initial + entry-0 prime + entry-1 prime + entry-0 drain + final
        assert len(writes) == 5
        assert writes[1]['entries'][0]['verification_status'] == 'PENDING'
        # entry-1 resolves while entry-0 is still pending
        assert writes[2]['entries'][0]['verification_status'] == 'PENDING'
        assert writes[2]['entries'][1]['verification_status'] == 'PASS'
        assert writes[3]['entries'][0]['verification_status'] == 'PASS'
        assert writes[4]['custom_script_status'] == 'PASS'

    def test_query_error_on_one_entry_continues_to_next(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry(), make_entry(
            evr_name='PWR_BUS_UNDERVOLT')]))
        make_client(mocker, {DATAPATH: 7})
        mocker.patch.object(wait_evr, 'openmct_evr_query_func',
                            return_value=mocker.Mock())
        vwe_mock = mocker.patch.object(
            wait_evr, 'verify_wait_evr',
            side_effect=[wait_evr.IngeniumOpenMCTError('query failed'),
                         iter([make_snapshot(make_predict_result())])])

        wait_evr.main()

        assert vwe_mock.call_count == 2
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert output['entries'][0]['verification_status'] == 'ERROR'
        assert output['entries'][1]['verification_status'] == 'PASS'

    def test_empty_entries_passes_without_query(self, mocker, mock_io):
        set_input(mocker, make_input([]))
        make_client(mocker, {DATAPATH: 7})
        query_func_mock, vwe_mock = patch_query(mocker, [])

        wait_evr.main()

        vwe_mock.assert_not_called()
        query_func_mock.assert_not_called()
        assert last_output_dict(mock_io)['custom_script_status'] == 'PASS'
