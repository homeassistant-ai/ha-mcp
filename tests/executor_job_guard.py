"""Fail a test that leaves a blocking job running in Core's executor.

When a test's ``hass`` stops, Core joins its executor threads for a short
while, logs "is still running at shutdown" with the stack of each thread that
is still busy, and raises ``SystemExit`` inside it
(``homeassistant.util.executor``). The job then ends wherever that exception
lands: usually quietly, but inside a finalizer the thread happens to be running
it is reported against whichever test is tearing down, far from the test that
started the job. The check fails the test whose teardown logged the warning,
with the thread's stack.
"""

from __future__ import annotations

import logging
from collections.abc import Generator

import pytest

_EXECUTOR_LOGGER = "homeassistant.util.executor"


class _StillRunning(logging.Handler):
    def __init__(self, messages: list[str]) -> None:
        super().__init__(logging.WARNING)
        self._messages = messages

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if "is still running at shutdown" in message:
            self._messages.append(message)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None]:
    messages: list[str] = []
    still_running = _StillRunning(messages)
    logger = logging.getLogger(_EXECUTOR_LOGGER)
    logger.addHandler(still_running)
    try:
        result = yield
    finally:
        logger.removeHandler(still_running)
    if messages:
        pytest.fail(
            "The test left a job running in Home Assistant's executor, which "
            "Core interrupted when it stopped. Wait for the job, or replace "
            "what started it (see tests/AGENTS.md):\n" + "\n".join(messages),
            pytrace=False,
        )
    return result
