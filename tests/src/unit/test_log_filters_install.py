"""SDK log filter installation and behavior under standalone and bundled names."""

import logging

import pytest

from custom_components.ha_mcp_tools.bundled_server import server_module
from ha_mcp.log_filters import (
    SessionDisconnectLogFilter,
    StatelessSessionLogFilter,
    install_sdk_log_filters,
)

_TARGET_LOGGERS = {
    "mcp.server.streamable_http": StatelessSessionLogFilter,
    "mcp.server.streamable_http_manager": SessionDisconnectLogFilter,
}


class TestInstallSdkLogFiltersIdempotent:
    """The in-process embedded server calls this on every reload without a
    process restart, so process-wide logger filter lists persist across
    calls -- a second call must not add a second instance of each filter."""

    def setup_method(self) -> None:
        """Snapshot each target logger's current filter list."""
        self._saved = {
            name: logging.getLogger(name).filters[:] for name in _TARGET_LOGGERS
        }

    def teardown_method(self) -> None:
        """Restore each target logger's filter list, undoing this test's calls."""
        for name, filters in self._saved.items():
            logging.getLogger(name).filters[:] = filters

    def test_second_call_does_not_duplicate_filters(self) -> None:
        """Calling the installer twice must not attach a filter twice."""
        install_sdk_log_filters()
        install_sdk_log_filters()

        for name, filter_cls in _TARGET_LOGGERS.items():
            matches = [
                f for f in logging.getLogger(name).filters if isinstance(f, filter_cls)
            ]
            assert len(matches) == 1, (
                f"{name} must carry exactly one {filter_cls.__name__}, got {len(matches)}"
            )


@pytest.fixture
def private_sdk_loggers(monkeypatch):
    http = server_module("_vendor.mcp.server.streamable_http").logger
    manager = server_module("_vendor.mcp.server.streamable_http_manager").logger
    for logger in (http, manager):
        monkeypatch.setattr(logger, "filters", [])
    server_module("log_filters").install_sdk_log_filters()
    return http, manager


def test_private_transport_filters_stateless_termination(private_sdk_loggers):
    http, _ = private_sdk_loggers
    for session, expected in [(None, False), ("real-session", True)]:
        record = http.makeRecord(
            http.name,
            logging.INFO,
            __file__,
            0,
            "Terminating session: %s",
            (session,),
            None,
        )
        assert bool(http.filter(record)) is expected


def test_private_session_manager_filters_disconnect_tracebacks(private_sdk_loggers):
    _, manager = private_sdk_loggers
    filters = server_module("log_filters")
    for error, level in [
        (filters.anyio.ClosedResourceError(), logging.WARNING),
        (ValueError(), logging.ERROR),
    ]:
        info = (type(error), error, None)
        record = manager.makeRecord(
            manager.name, logging.ERROR, __file__, 0, "Session crashed", (), info
        )
        assert manager.filter(record)
        assert record.levelno == level
        assert record.exc_info == (None if level == logging.WARNING else info)
