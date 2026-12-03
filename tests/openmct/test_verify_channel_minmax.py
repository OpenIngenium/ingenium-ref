"""
Tests for steps/openmct/verify_channel_minmax/verify_channel_minmax.py

`main()` reads/writes files via ing_lib.steps helpers and issues a single
batched query_channel_minmax_dp call against an OpenMCTAPIClient; those
dependencies are mocked here so tests focus on the script-level datapath
gate, query construction, min/max sample selection, and entry output
mapping.
"""
import pytest

import verify_channel_minmax

DATAPATH = 'ops/flight/datapath1'


def make_input(entries, datapath=DATAPATH, states=None):
    input_dict = {
        'inputs': {
            'datapath': datapath,
            'start_time': '2026-229T22:00:00',
            'end_time': '2026-229T23:00:00',
            'timeout': None,
        },
        'entries': entries,
    }
    if states is not None:
        input_dict['states'] = states
    return input_dict


def make_entry(channel_id='E-0001', channel_name='E-0001,BUS_VOLTAGE',
               dn_eu='EU', min_max='MAX',
               verification_condition='GREATER_THAN,28,,'):
    return {
        'entry_inputs': {
            'channel_id': channel_id,
            'channel_name': channel_name,
            'dn_eu': dn_eu,
            'min_max': min_max,
            'verification_condition': verification_condition,
        },
    }


def make_minmax_row(channel_id='E-0001', dn='101', eu='29.7',
                    ert='2026-229T22:30:10.000'):
    """A ChannelMinMaxSample row as returned by /channels/minmax."""
    return {
        'channel_id': channel_id,
        'dn': dn,
        'eu': eu,
        'ert': ert,
        'scet': '2026-229T10:30:05.000',
        'sclk': '123456789',
        'lst': 'Sol-1234',
        'record_type': 'realtime',
        'dn_alarm_state': 'NONE',
        'eu_alarm_state': 'NONE',
        'module': 'test_module',
        'realtime': 'true',
        'dss_id': '25',
        'is_stale': 0,
        'eu_or_dn': 'MAX',
    }


@pytest.fixture(autouse=True)
def mock_io(mocker):
    """Mock the file I/O helpers used by main() so no real files are touched."""
    mocker.patch.object(verify_channel_minmax, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(verify_channel_minmax, 'write_output_file')
    return write_mock


def set_input(mocker, input_dict):
    mocker.patch.object(verify_channel_minmax, 'read_input_file',
                        return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, downlink_sessions=None, minmax_rows=None):
    client = mocker.Mock()
    client.downlink_sessions = dict(
        downlink_sessions if downlink_sessions is not None else {DATAPATH: 7})
    client.query_channel_minmax_dp.return_value = (
        minmax_rows if minmax_rows is not None else [make_minmax_row()])
    mocker.patch.object(verify_channel_minmax, 'OpenMCTAPIClient',
                        return_value=client)
    return client


class TestDatapathGating:
    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        mocker.patch.object(verify_channel_minmax, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            verify_channel_minmax.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_get_downlink_sessions_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        client = make_client(mocker)
        client.get_downlink_sessions.side_effect = (
            verify_channel_minmax.IngeniumOpenMCTError('proxy down'))

        with pytest.raises(SystemExit) as excinfo:
            verify_channel_minmax.main()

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
            verify_channel_minmax.main()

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
            verify_channel_minmax.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'query construction failed' in output['output_summary'].lower()
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_missing_channel_id_and_name_aborts(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry(channel_id='', channel_name='')]))
        make_client(mocker)

        with pytest.raises(SystemExit) as excinfo:
            verify_channel_minmax.main()

        assert excinfo.value.code == -1
        assert 'entry 0' in last_output_dict(mock_io)['output_summary']

    def test_invalid_min_max_aborts(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry(min_max='MIDDLE')]))
        make_client(mocker)

        with pytest.raises(SystemExit) as excinfo:
            verify_channel_minmax.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert 'entry 0' in output['output_summary']
        assert 'min_max' in output['output_summary']

    def test_channel_name_fallback_resolves_id(self, mocker, mock_io):
        entry = make_entry(channel_id='', channel_name='E-0009,PACKET_TEMP')
        set_input(mocker, make_input([entry]))
        client = make_client(mocker)

        verify_channel_minmax.main()

        assert client.query_channel_minmax_dp.call_args[1]['channel_ids'] == ['E-0009']

    def test_query_called_once_with_resolved_window(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry('E-0001', 'E-0001,BUS_VOLTAGE'),
            make_entry('T-0042', 'T-0042,BATT_TEMP', min_max='MIN',
                       verification_condition='LESS_THAN,10,,'),
            make_entry('E-0001', 'E-0001,BUS_VOLTAGE', min_max='MIN'),
        ]))
        client = make_client(mocker)

        verify_channel_minmax.main()

        client.query_channel_minmax_dp.assert_called_once()
        args, kwargs = client.query_channel_minmax_dp.call_args
        assert args[0] == DATAPATH
        # The duplicate channel_id is collapsed into one batched query
        assert kwargs['channel_ids'] == ['E-0001', 'T-0042']
        assert kwargs['size'] > 1
        assert str(kwargs['start_time'].year) == '2026'
        assert kwargs['end_time'] > kwargs['start_time']

    def test_bad_window_aborts(self, mocker, mock_io):
        input_dict = make_input([make_entry()])
        input_dict['inputs'].update({'end_time': None, 'timeout': None})
        set_input(mocker, input_dict)
        make_client(mocker)

        with pytest.raises(SystemExit) as excinfo:
            verify_channel_minmax.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])


class TestVerification:
    def test_pass_populates_entry_outputs(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker)

        verify_channel_minmax.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        entry = output['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs'] == {
            'measured_value': '29.7',
            'actual_value': '29.7',
            'telem_time': '2026-229T22:30:10.000',
            'channel_id': 'E-0001',
            'dn': '101',
            'eu': '29.7',
            'ert': '2026-229T22:30:10.000',
            'scet': '2026-229T10:30:05.000',
            'sclk': '123456789',
            'lst': 'Sol-1234',
            'record_type': 'realtime',
            'dn_alarm_state': 'NONE',
            'eu_alarm_state': 'NONE',
            'module': 'test_module',
            'realtime': 'true',
            'dss_id': '25',
            'is_stale': 0,
        }
        assert output['states']['channel_variables'] == {'E-0001': '29.7'}

    def test_max_selects_largest_value(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, minmax_rows=[
            make_minmax_row(dn='101', eu='29.7', ert='2026-229T22:30:10.000'),
            make_minmax_row(dn='95', eu='28.1', ert='2026-229T22:05:00.000'),
        ])

        verify_channel_minmax.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['actual_value'] == '29.7'
        assert entry['entry_outputs']['telem_time'] == '2026-229T22:30:10.000'

    def test_min_selects_smallest_value(self, mocker, mock_io):
        entry = make_entry(min_max='MIN',
                           verification_condition='LESS_THAN,28,,')
        set_input(mocker, make_input([entry]))
        make_client(mocker, minmax_rows=[
            make_minmax_row(dn='101', eu='29.7', ert='2026-229T22:30:10.000'),
            make_minmax_row(dn='90', eu='26.4', ert='2026-229T22:05:00.000'),
        ])

        verify_channel_minmax.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['actual_value'] == '26.4'
        assert entry['entry_outputs']['telem_time'] == '2026-229T22:05:00.000'

    def test_min_max_evaluates_dn_column(self, mocker, mock_io):
        entry = make_entry(dn_eu='DN', min_max='MAX',
                           verification_condition='GREATER_THAN,100,,')
        set_input(mocker, make_input([entry]))
        make_client(mocker, minmax_rows=[
            # EU max row but not the DN max
            make_minmax_row(dn='99', eu='30.5', ert='2026-229T22:10:00.000'),
            make_minmax_row(dn='101', eu='29.7', ert='2026-229T22:30:10.000'),
        ])

        verify_channel_minmax.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['measured_value'] == '101'
        assert entry['entry_outputs']['actual_value'] == '101'

    def test_fail_result_marks_entry_and_script_fail(self, mocker, mock_io):
        entry = make_entry(verification_condition='GREATER_THAN,30,,')
        set_input(mocker, make_input([entry]))
        make_client(mocker)

        verify_channel_minmax.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'FAIL'
        assert output['entries'][0]['verification_status'] == 'FAIL'

    def test_no_rows_marks_entry_fail(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, minmax_rows=[])

        verify_channel_minmax.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'FAIL'
        assert output['entries'][0]['verification_status'] == 'FAIL'
        assert output['states']['channel_variables'] == {}

    def test_non_numeric_rows_skipped(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, minmax_rows=[
            make_minmax_row(dn='N/A', eu='OFF', ert='2026-229T22:10:00.000'),
            make_minmax_row(dn='101', eu='29.7', ert='2026-229T22:30:10.000'),
        ])

        verify_channel_minmax.main()

        entry = last_output_dict(mock_io)['entries'][0]
        assert entry['verification_status'] == 'PASS'
        assert entry['entry_outputs']['actual_value'] == '29.7'

    def test_all_non_numeric_rows_evaluates_as_no_data(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, minmax_rows=[
            make_minmax_row(dn='N/A', eu='OFF'),
        ])

        verify_channel_minmax.main()

        output = last_output_dict(mock_io)
        assert output['entries'][0]['verification_status'] == 'FAIL'

    def test_query_error_marks_entries_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        client = make_client(mocker)
        client.query_channel_minmax_dp.side_effect = (
            verify_channel_minmax.IngeniumOpenMCTError('query failed'))

        with pytest.raises(SystemExit) as excinfo:
            verify_channel_minmax.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_empty_entries_passes_without_query(self, mocker, mock_io):
        set_input(mocker, make_input([]))
        client = make_client(mocker)

        verify_channel_minmax.main()

        client.query_channel_minmax_dp.assert_not_called()
        assert last_output_dict(mock_io)['custom_script_status'] == 'PASS'

    def test_same_channel_different_min_max(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry(min_max='MAX',
                       verification_condition='GREATER_THAN,29,,'),
            make_entry(min_max='MIN',
                       verification_condition='LESS_THAN,27,,'),
        ]))
        make_client(mocker, minmax_rows=[
            make_minmax_row(dn='101', eu='29.7', ert='2026-229T22:30:10.000'),
            make_minmax_row(dn='90', eu='26.4', ert='2026-229T22:05:00.000'),
        ])

        verify_channel_minmax.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        assert output['entries'][0]['entry_outputs']['actual_value'] == '29.7'
        assert output['entries'][1]['entry_outputs']['actual_value'] == '26.4'
        # Last evaluated result wins the channel_variables slot
        assert output['states']['channel_variables'] == {'E-0001': '26.4'}
