"""A test that leaves a blocking job in Core's executor fails by name.

Core interrupts such a job with ``SystemExit`` when the test's ``hass`` stops,
and the interrupt can surface in a later test's teardown instead.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

_REPO = Path(__file__).resolve().parents[3]

_JOBS = """
import asyncio
import threading


def _busy(stop, started=None):
    if started is not None:
        started.set()
    while not stop.wait(0.01):
        pass


async def test_leaves_a_job_running(hass):
    # Core cancels a job still in the executor's queue when ``hass`` stops,
    # without a warning, so the job must be running first.
    started = threading.Event()
    hass.async_add_executor_job(_busy, threading.Event(), started)
    while not started.is_set():
        await asyncio.sleep(0.01)


async def test_waits_for_its_job(hass):
    stop = threading.Event()
    job = hass.async_add_executor_job(_busy, stop)
    stop.set()
    await job
"""


def test_a_job_left_in_the_executor_fails_the_test_that_left_it(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blocking job a test leaves behind is interrupted at shutdown, and the
    interrupt can break whichever test is tearing down when it lands."""
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        'pytest_plugins = ["pytest_homeassistant.plugins", '
        '"tests.executor_job_guard"]\n'
    )
    pytester.makepyfile(test_jobs=_JOBS)
    # The inner run's directory has no ``pyproject.toml``, so it repeats the
    # entry points the repository's own configuration turns off.
    result = pytester.runpytest_subprocess(
        "-p",
        "no:pytest_homeassistant",
        "-p",
        "no:respx",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
        "-o",
        "asyncio_mode=auto",
    )
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at teardown of test_leaves_a_job_running*",
            "*left a job running in Home Assistant's executor*",
            "*in _busy*",
        ]
    )
