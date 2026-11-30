"""
Tests for steps/openmct/graph_telem/graph_telem.py

`main()` reads/writes files via ing_lib.steps helpers and drives an
OpenMCTAPIClient; those dependencies are mocked here so tests focus on the
step's time-window validation, telemetry collection, querying, and series
formatting.
"""
from datetime import datetime, timezone

import pytest

import graph_telem
from ing_lib.steps import InputError


def make_input(entries, **inputs):
    defaults = {
        'start_time': '2026-229T22:00:00',
        'end_time': '2026-229T23:00:00',
        'timeout': None,
        'time_domain': 'ERT',
    }
    defaults.update(inputs)
    return {'inputs': defaults, 'entries': entries}


def make_entry(datapath='ops/flight/datapath1', channel='E-0001,BUS_VOLTAGE',
               dn_eu='EU', evr_level=None, evr_id=None, evr_name=None,
               evr_message=None):
    return {
        'entry_inputs': {
            'datapath': datapath,
            'channel': channel,
            'dn_eu': dn_eu,
            'evr_level': evr_level,
            'evr_id': evr_id,
            'evr_name': evr_name,
            'evr_message': evr_message,
        },
    }


@pytest.fixture(autouse=True)
def mock_io(mocker):
    """Mock the file I/O helpers used by main() so no real files are touched."""
    mocker.patch.object(graph_telem, 'get_input_output_paths',
                        return_value=('/tmp/in.json', '/tmp/out.json'))
    write_mock = mocker.patch.object(graph_telem, 'write_output_file')
    mocker.patch.object(graph_telem, 'write_series_file')
    return write_mock


def set_input(mocker, input_dict):
    mocker.patch.object(graph_telem, 'read_input_file', return_value=input_dict)


def last_output_dict(write_mock):
    return write_mock.call_args_list[-1][0][0]


def make_client(mocker, downlink_sessions, channel_rows=None, evr_rows=None):
    client = mocker.Mock()
    client.downlink_sessions = dict(downlink_sessions)
    client.query_channels_dp.return_value = (
        channel_rows if channel_rows is not None else [])
    client.query_evrs_dp.return_value = (
        evr_rows if evr_rows is not None else [])
    mocker.patch.object(graph_telem, 'OpenMCTAPIClient', return_value=client)
    return client


def channel_row(channel_id, ert, dn='1.0', eu='10.0', scet=None, sclk=None):
    return {
        'channel_id': channel_id,
        'dn': dn,
        'eu': eu,
        'ert': ert,
        'scet': scet or ert,
        'sclk': sclk or '900.5',
    }


def evr_row(name, ert, message='some message', level='ACTIVITY_LO',
            event_id='42', sclk='900.5'):
    return {
        'name': name,
        'level': level,
        'message': message,
        'event_id': event_id,
        'ert': ert,
        'scet': ert,
        'sclk': sclk,
    }


class TestResolveTimeWindow:
    """resolve_time_window is imported from ing_lib.steps when available and
    falls back to a local copy; exercise it through the module either way."""

    def test_start_and_end(self):
        start, end = graph_telem.resolve_time_window(
            start_time='2026-229T22:00:00', end_time='2026-229T23:00:00')
        assert start == datetime(2026, 8, 17, 22, tzinfo=timezone.utc)
        assert end == datetime(2026, 8, 17, 23, tzinfo=timezone.utc)
        assert start.tzinfo is not None and end.tzinfo is not None

    def test_start_and_timeout(self):
        start, end = graph_telem.resolve_time_window(
            start_time='2026-229T22:00:00', timeout=600)
        assert (end - start).total_seconds() == 600

    def test_end_and_timeout(self):
        start, end = graph_telem.resolve_time_window(
            end_time='2026-229T23:00:00', timeout=600)
        assert (end - start).total_seconds() == 600
        assert end == datetime(2026, 8, 17, 23, tzinfo=timezone.utc)

    @pytest.mark.parametrize('kwargs', [
        {},
        {'start_time': '2026-229T22:00:00'},
        {'end_time': '2026-229T23:00:00'},
        {'timeout': 60},
        {'start_time': '2026-229T22:00:00', 'end_time': '2026-229T23:00:00',
         'timeout': 60},
    ])
    def test_requires_exactly_two(self, kwargs):
        with pytest.raises(InputError):
            graph_telem.resolve_time_window(**kwargs)

    @pytest.mark.parametrize('bad', [
        '2026-08-17T22:00:00Z', '2026-08-17 22:00:00', 'next tuesday', '229',
    ])
    def test_non_doy_rejected(self, bad):
        with pytest.raises(InputError):
            graph_telem.resolve_time_window(start_time=bad, timeout=60)

    def test_end_before_start_rejected(self):
        with pytest.raises(InputError):
            graph_telem.resolve_time_window(
                start_time='2026-229T23:00:00', end_time='2026-229T22:00:00')

    def test_fractional_doy_seconds(self):
        start, end = graph_telem.resolve_time_window(
            start_time='2026-229T22:00:00.500', timeout=1)
        assert start.microsecond == 500000
        assert (end - start).total_seconds() == 1


class TestMain:
    def test_lib_missing_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        mocker.patch.object(graph_telem, 'OpenMCTAPIClient', None)

        with pytest.raises(SystemExit) as excinfo:
            graph_telem.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_client_init_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        mocker.patch.object(graph_telem, 'OpenMCTAPIClient',
                            side_effect=ValueError('bad config'))

        with pytest.raises(SystemExit) as excinfo:
            graph_telem.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_get_downlink_sessions_failure_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        client = make_client(mocker, {'ops/flight/datapath1': 1})
        client.get_downlink_sessions.side_effect = graph_telem.IngeniumOpenMCTError('proxy down')

        with pytest.raises(SystemExit) as excinfo:
            graph_telem.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'Failed to list downlink sessions' in output['output_summary']
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_unbound_datapath_fails_step_and_identifies_entries(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry('ops/flight/datapath1'),
            make_entry('ops/flight/datapath_bad'),
        ]))
        make_client(mocker, {'ops/flight/datapath1': 1, 'ops/flight/datapath2': 2})

        with pytest.raises(SystemExit) as excinfo:
            graph_telem.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        # The offending entry is identified by index and datapath; the
        # available downlink data paths are listed.
        assert 'entry 1' in output['output_summary']
        assert 'ops/flight/datapath_bad' in output['output_summary']
        assert 'ops/flight/datapath1' in output['output_summary']
        # Only the offending entry is flagged ERROR; the valid one stays PENDING
        assert output['entries'][0]['verification_status'] == 'PENDING'
        assert output['entries'][1]['verification_status'] == 'ERROR'


class TestTimeWindowInputs:
    def test_invalid_window_combination_errors(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()],
                                     start_time=None, end_time=None, timeout=60))
        make_client(mocker, {'ops/flight/datapath1': 1})

        with pytest.raises(SystemExit) as excinfo:
            graph_telem.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert all(e['verification_status'] == 'ERROR' for e in output['entries'])

    def test_non_doy_time_errors(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()], start_time='2026-08-17T22:00:00Z'))
        make_client(mocker, {'ops/flight/datapath1': 1})

        with pytest.raises(SystemExit):
            graph_telem.main()
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_invalid_time_domain_errors(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()], time_domain='SCLK_SCET'))
        make_client(mocker, {'ops/flight/datapath1': 1})

        with pytest.raises(SystemExit):
            graph_telem.main()
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'time_domain' in output['output_summary']

    def test_timeout_offset_window(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()],
                                     start_time='2026-229T22:00:00',
                                     end_time=None, timeout=3600))
        client = make_client(mocker, {'ops/flight/datapath1': 1})

        graph_telem.main()

        output = last_output_dict(mock_io)
        assert output['outputs']['query_start'] == '2026-229T22:00:00.000'
        assert output['outputs']['query_end'] == '2026-229T23:00:00.000'
        _, kwargs = client.query_channels_dp.call_args
        assert (kwargs['end_time'] - kwargs['start_time']).total_seconds() == 3600


class TestCollection:
    def test_malformed_channel_errors(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry(channel=',BUS_VOLTAGE')]))
        make_client(mocker, {'ops/flight/datapath1': 1})

        with pytest.raises(SystemExit):
            graph_telem.main()
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    def test_entry_with_nothing_to_graph_errors(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry(channel=None)]))
        make_client(mocker, {'ops/flight/datapath1': 1})

        with pytest.raises(SystemExit):
            graph_telem.main()
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'nothing to graph' in output['output_summary']


class TestQueries:
    def test_channels_queried_once_per_datapath(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry(channel='E-0001,BUS_VOLTAGE'),
            make_entry(channel='E-0001,BUS_VOLTAGE'),  # same channel, duped
            make_entry(channel='T-0042,BATT_TEMP', dn_eu='DN'),
        ]))
        client = make_client(mocker, {'ops/flight/datapath1': 1})

        graph_telem.main()

        client.query_channels_dp.assert_called_once()
        args, kwargs = client.query_channels_dp.call_args
        assert args[0] == 'ops/flight/datapath1'
        assert kwargs['channel_ids'] == ['E-0001', 'T-0042']

    def test_channels_queried_per_unique_datapath(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry(datapath='ops/flight/datapath1'),
            make_entry(datapath='ops/flight/datapath2'),
        ]))
        client = make_client(mocker, {'ops/flight/datapath1': 1,
                                      'ops/flight/datapath2': 2})

        graph_telem.main()

        assert client.query_channels_dp.call_count == 2
        called_paths = {c[0][0] for c in client.query_channels_dp.call_args_list}
        assert called_paths == {'ops/flight/datapath1', 'ops/flight/datapath2'}

    def test_evrs_queried_per_unique_filter_combo(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry(channel=None, evr_level='WARNING_HI',
                       evr_name='PWR_BUS_UNDERVOLT'),
            make_entry(channel=None, evr_level='WARNING_HI',
                       evr_name='PWR_BUS_UNDERVOLT'),  # duplicate combo
            make_entry(channel=None, evr_level='ACTIVITY_LO',
                       evr_name='ELEC_001_INIT'),
        ]))
        client = make_client(mocker, {'ops/flight/datapath1': 1})

        graph_telem.main()

        assert client.query_evrs_dp.call_count == 2
        name_args = {c.kwargs['names'] for c in
                     client.query_evrs_dp.call_args_list}
        assert name_args == {'PWR_BUS_UNDERVOLT', 'ELEC_001_INIT'}

    def test_channel_query_error_flags_entries_on_datapath(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry(datapath='ops/flight/datapath1'),
            make_entry(datapath='ops/flight/datapath2'),
        ]))
        client = make_client(mocker, {'ops/flight/datapath1': 1,
                                      'ops/flight/datapath2': 2})

        def query(dp, **kwargs):
            if dp == 'ops/flight/datapath2':
                raise graph_telem.IngeniumOpenMCTError('timeout')
            return []
        client.query_channels_dp.side_effect = query

        with pytest.raises(SystemExit) as excinfo:
            graph_telem.main()

        assert excinfo.value.code == -1
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert output['entries'][1]['verification_status'] == 'ERROR'
        assert output['entries'][0]['verification_status'] == 'PENDING'

    def test_evr_query_error_exits_with_error(self, mocker, mock_io):
        set_input(mocker, make_input([
            make_entry(channel=None, evr_name='PWR_BUS_UNDERVOLT'),
        ]))
        client = make_client(mocker, {'ops/flight/datapath1': 1})
        client.query_evrs_dp.side_effect = graph_telem.IngeniumOpenMCTError('boom')

        with pytest.raises(SystemExit) as excinfo:
            graph_telem.main()

        assert excinfo.value.code == -1
        assert last_output_dict(mock_io)['custom_script_status'] == 'ERROR'

    @pytest.mark.parametrize('domain,expected', [
        ('ERT', 'ert'), ('SCET', 'scet'), ('SCLK', 'ert'),
    ])
    def test_time_domain_drives_query_domain(self, mocker, mock_io, domain, expected):
        # SCLK cannot bound an MCWS query; bounds stay ERT and sclk supplies x
        set_input(mocker, make_input([make_entry()], time_domain=domain))
        client = make_client(mocker, {'ops/flight/datapath1': 1})

        graph_telem.main()

        _, kwargs = client.query_channels_dp.call_args
        assert kwargs['time_domain'] == expected


class TestSeriesAndOutputs:
    def test_successful_run_writes_series_and_counts(self, mocker, mock_io):
        rows = [
            channel_row('E-0001', '2026-229T22:00:10.000', dn='1', eu='28.1'),
            channel_row('E-0001', '2026-229T22:00:20.000', dn='2', eu='28.4'),
            channel_row('T-0042', '2026-229T22:00:15.000', dn='5', eu='35.0'),
        ]
        evrs = [
            evr_row('PWR_BUS_UNDERVOLT', '2026-229T22:30:00.000',
                    message='bus undervolt'),
        ]
        set_input(mocker, make_input([
            make_entry(channel='E-0001,BUS_VOLTAGE', dn_eu='EU'),
            make_entry(channel='T-0042,BATT_TEMP', dn_eu='DN'),
            make_entry(channel=None, evr_name='PWR_BUS_UNDERVOLT',
                       evr_level='WARNING_HI'),
        ]))
        client = make_client(mocker, {'ops/flight/datapath1': 1},
                             channel_rows=rows)
        client.query_evrs_dp.return_value = evrs

        graph_telem.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        assert output['entries'][0]['entry_outputs']['num_channel_samples'] == 2
        assert output['entries'][1]['entry_outputs']['num_channel_samples'] == 1
        assert output['entries'][2]['entry_outputs']['num_evr_records'] == 1
        assert output['outputs']['query_start'] == '2026-229T22:00:00.000'
        assert output['outputs']['query_end'] == '2026-229T23:00:00.000'
        assert 'Graphed 3 channel sample(s)' in output['output_summary']

        series_arg = graph_telem.write_series_file.call_args_list[-1][0][0]
        telem = series_arg['telem_series']
        assert telem['timetype'] == 'ERT'

        by_name = {s['name']: s for s in telem['series']}
        assert by_name['E-0001']['series_type'] == 'HORIZONTAL'
        assert by_name['E-0001']['data'] == [
            ('2026-229T22:00:10.000', 28.1), ('2026-229T22:00:20.000', 28.4)]
        assert by_name['T-0042']['data'] == [('2026-229T22:00:15.000', 5.0)]
        assert by_name['PWR_BUS_UNDERVOLT']['series_type'] == 'VERTICAL'
        assert by_name['PWR_BUS_UNDERVOLT']['data'] == [
            ('2026-229T22:30:00.000', 'bus undervolt')]

        colors = [s['color'] for s in telem['series']]
        assert all(c in graph_telem.SERIES_COLOR_PALETTE for c in colors)
        assert len(set(colors)) == len(colors)

    def test_dn_and_eu_same_channel_disambiguated(self, mocker, mock_io):
        rows = [channel_row('E-0001', '2026-229T22:00:10.000', dn='7', eu='28.0')]
        set_input(mocker, make_input([
            make_entry(channel='E-0001,BUS_VOLTAGE', dn_eu='DN'),
            make_entry(channel='E-0001,BUS_VOLTAGE', dn_eu='EU'),
        ]))
        make_client(mocker, {'ops/flight/datapath1': 1}, channel_rows=rows)

        graph_telem.main()

        series_arg = graph_telem.write_series_file.call_args_list[-1][0][0]
        names = {s['name'] for s in series_arg['telem_series']['series']}
        assert names == {'E-0001 (DN)', 'E-0001 (EU)'}

    def test_sclk_domain_uses_sclk_column(self, mocker, mock_io):
        rows = [channel_row('E-0001', '2026-229T22:00:10.000', sclk='910.25')]
        set_input(mocker, make_input([make_entry()], time_domain='SCLK'))
        make_client(mocker, {'ops/flight/datapath1': 1}, channel_rows=rows)

        graph_telem.main()

        series_arg = graph_telem.write_series_file.call_args_list[-1][0][0]
        telem = series_arg['telem_series']
        assert telem['timetype'] == 'SCLK'
        assert telem['series'][0]['data'][0][0] == 910.25

    def test_evr_client_side_filters(self, mocker, mock_io):
        evrs = [
            evr_row('ELEC_001_INIT', '2026-229T22:05:00.000',
                    message='init complete', event_id='42'),
            evr_row('ELEC_001_INIT', '2026-229T22:06:00.000',
                    message='other message', event_id='42'),
            evr_row('ELEC_001_INIT', '2026-229T22:07:00.000',
                    message='init complete', event_id='43'),
        ]
        set_input(mocker, make_input([
            make_entry(channel=None, evr_name='ELEC_001_INIT',
                       evr_id='42', evr_message='init complete'),
        ]))
        make_client(mocker, {'ops/flight/datapath1': 1}, evr_rows=evrs)

        graph_telem.main()

        output = last_output_dict(mock_io)
        assert output['entries'][0]['entry_outputs']['num_evr_records'] == 1
        series_arg = graph_telem.write_series_file.call_args_list[-1][0][0]
        evr_series = series_arg['telem_series']['series'][0]
        assert evr_series['data'] == [('2026-229T22:05:00.000', 'init complete')]

    def test_empty_results_pass(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        make_client(mocker, {'ops/flight/datapath1': 1})

        graph_telem.main()

        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'PASS'
        assert output['entries'][0]['entry_outputs']['num_channel_samples'] == 0
        series_arg = graph_telem.write_series_file.call_args_list[-1][0][0]
        assert series_arg['telem_series']['series'][0]['data'] == []
