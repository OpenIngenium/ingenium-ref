"""
Shared pytest fixtures for the OpenMCT adaptation step tests.
"""
import sys
import os

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OPENMCT_STEPS_DIR = os.path.join(REPO_ROOT, 'steps', 'openmct')

# Required so `import send_cmd` / `import send_cmd_sse` / `import uplink_file` /
# `import graph_telem` / `import verify_channel_minmax` / `import
# wait_verify_channel` / `import wait_evr` / `import datapath` work in their
# respective test modules
for _step_name in ('send_cmd', 'send_cmd_sse', 'uplink_file', 'graph_telem',
                   'verify_channel_minmax', 'wait_verify_channel', 'wait_evr',
                   'datapath'):
    _step_dir = os.path.join(OPENMCT_STEPS_DIR, _step_name)
    if _step_dir not in sys.path:
        sys.path.insert(0, _step_dir)

OPENMCT_ENV_VARS = [
    'OPENMCT_URL',
    'OPENMCT_VERIFY_SSL',
    'OPENMCT_FSW_CMD_COUNT_CHANNEL',
    'OPENMCT_HW_CMD_COUNT_CHANNEL',
    'OPENMCT_FILES_RECEIVED_CHANNEL',
]


@pytest.fixture(autouse=True)
def clean_openmct_env(monkeypatch):
    """Ensure OPENMCT_* environment variables never leak between tests."""
    for var in OPENMCT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    yield
