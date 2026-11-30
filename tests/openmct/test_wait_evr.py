"""
Tests for steps/openmct/wait_evr/wait_evr.py

`main()` reads/writes files via ing_lib.steps helpers and drives an
OpenMCTAPIClient; those dependencies are mocked here so tests focus on the
step's per-entry datapath validation gate.
"""
import pytest

import wait_evr


def make_input(entries):
    return {
        'inputs': {'start_time': '2026-08-17T22:00:00Z', 'timeout': 60, 'lookback': 10},
        'entries': entries,
    }


def make_entry(datapath='ops/flight/datapath1'):
    return {
        'entry_inputs': {
            'datapath': datapath,
            'evr_level': 'ACTIVITY_LO',
            'evr_id': '42',
            'evr_name': 'ELEC_001_INIT',
            'message_filter': 'init complete',
            'verification_condition': 'EXISTS',
        },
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


class TestMain:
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
        client = make_client(mocker, {'ops/flight/datapath1': 1})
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
            make_entry('ops/flight/datapath1'),
            make_entry('ops/flight/datapath_bad'),
        ]))
        make_client(mocker, {'ops/flight/datapath1': 1, 'ops/flight/datapath2': 2})

        with pytest.raises(SystemExit) as excinfo:
            wait_evr.main()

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

    def test_bound_datapath_proceeds_to_step_logic(self, mocker, mock_io):
        set_input(mocker, make_input([make_entry()]))
        client = make_client(mocker, {'ops/flight/datapath1': 7})

        with pytest.raises(SystemExit):
            wait_evr.main()

        client.get_downlink_sessions.assert_called_once()
        output = last_output_dict(mock_io)
        assert output['custom_script_status'] == 'ERROR'
        assert 'stub' in output['output_summary']
