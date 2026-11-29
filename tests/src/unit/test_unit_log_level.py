"""The unit suite logs at INFO whatever the verbosity.

Core's test plugin turns DEBUG on only when pytest runs verbose, so without the
suite's own setting a quiet run takes other code paths than a verbose one. At
DEBUG, every test's captured log is many times larger, and pytest keeps it
until the run ends.
"""

import logging
import os
import subprocess
import sys
from pathlib import Path

QUIET_RUN = "HA_MCP_UNIT_LOG_LEVEL_QUIET_RUN"
REPO = Path(__file__).resolve().parents[3]


def test_quiet_and_verbose_runs_log_at_info() -> None:
    """Checked here and in a quiet pytest of its own: the repository's options
    make this run verbose, where Core's plugin turns DEBUG on."""
    assert logging.getLogger().level == logging.INFO
    if os.environ.get(QUIET_RUN):
        return
    env = {k: v for k, v in os.environ.items() if k != "UNIT_TEST_SHARD"}
    quiet = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", __file__],
        cwd=REPO,
        env={**env, QUIET_RUN: "1"},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert quiet.returncode == 0, quiet.stdout[-2000:] + quiet.stderr[-2000:]
