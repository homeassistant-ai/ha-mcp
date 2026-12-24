"""A journal read's line format is Supervisor's to name, and needs the component."""

from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient

from ._error_log_core import call_logs, numbered_log, serve_log
from ._error_log_core import log_file as log_file
from ._tool_errors import error_body
from ._tools_addons_core import Supervisor
from ._tools_addons_core import core_supervisor as core_supervisor
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app

WINDOW = {
    "start_time": "2026-11-27T17:59:00+00:00",
    "end_time": "2026-11-27T18:05:00+00:00",
}


def _formats(supervisor: Supervisor, path: str = "/host/logs") -> set[str | None]:
    return {query.get("format") for query in supervisor.queries(path)}


@pytest.mark.parametrize(
    "read",
    [
        {},
        {"hours_back": 1},
        {"hours_back": 1, "search": "started"},
        {"boot": 0},
        WINDOW,
    ],
    ids=["tail", "page", "window search", "boot", "exact window"],
)
async def test_every_journal_read_asks_for_the_chosen_format(
    component_core_client: HomeAssistantClient,
    core_supervisor: Supervisor,
    read: dict[str, Any],
) -> None:
    path = "/host/logs/boots/0" if "boot" in read else "/host/logs"
    core_supervisor.reply("GET", path, text="2026-11-27 18:00:00.000 started\n")
    result = await call_logs(
        component_core_client,
        source="system_service",
        slug="host",
        log_format="timestamp",
        **read,
    )
    assert result["log"] == "2026-11-27 18:00:00.000 started"
    assert _formats(core_supervisor, path) == {"timestamp"}
    assert not result.get("warnings")


async def test_a_page_that_continues_keeps_the_format(
    component_core_client: HomeAssistantClient, core_supervisor: Supervisor
) -> None:
    """The call the response tells the agent to make names the format too."""
    path = "/host/logs"
    core_supervisor.reply(
        "GET", path, text="one\ntwo\n", headers={"X-First-Cursor": "c1"}
    )
    result = await call_logs(
        component_core_client,
        source="system_service",
        slug="host",
        hours_back=1,
        limit=1,
        log_format="timestamp",
    )
    assert "log_format='timestamp'" in result["pagination_hint"]


async def test_an_unknown_format_is_refused_with_the_ones_supervisor_has(
    component_core_client: HomeAssistantClient, core_supervisor: Supervisor
) -> None:
    from aiohasupervisor.models import LogFormat

    with pytest.raises(ToolError) as refused:
        await call_logs(
            component_core_client,
            source="system_service",
            slug="host",
            log_format="fancy",
        )
    message = error_body(refused)["error"]["message"]
    assert all(name.value in message for name in LogFormat)
    assert not _formats(core_supervisor)


async def test_without_the_component_a_format_is_refused(
    core_client: HomeAssistantClient, core_supervisor: Supervisor
) -> None:
    """The API route would return lines in another format than asked for."""
    with pytest.raises(ToolError) as refused:
        await call_logs(
            core_client, source="system_service", slug="host", log_format="timestamp"
        )
    assert error_body(refused)["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert not _formats(core_supervisor)


async def test_an_exact_core_window_with_a_format_reads_the_journal(
    log_file: Path,
    component_core_client: HomeAssistantClient,
    core_supervisor: Supervisor,
) -> None:
    """Core's own log file has one format, so the file would come back in
    another than asked for."""
    await serve_log(log_file, numbered_log(3))
    core_supervisor.reply("GET", "/core/logs", text="2026-11-27 18:00:00.000 up\n")

    result = await call_logs(
        component_core_client, source="error_log", log_format="timestamp", **WINDOW
    )

    assert result["log"] == "2026-11-27 18:00:00.000 up"
    assert _formats(core_supervisor, "/core/logs") == {"timestamp"}


async def test_a_timeline_says_it_ignored_the_format(
    component_core_client: HomeAssistantClient, core_supervisor: Supervisor
) -> None:
    core_supervisor.reply("GET", "/addons/core_ssh/logs", text="")

    result = await call_logs(
        component_core_client,
        sources=["app:core_ssh"],
        log_format="timestamp",
        **WINDOW,
    )

    assert any("log_format" in warning for warning in result["warnings"])


async def test_a_read_without_a_line_format_says_it_was_ignored(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, log_file: Any
) -> None:
    """Core's records are recognised by their own header, which a format changes."""
    result = await call_logs(
        component_core_client, source="error_log", log_format="timestamp"
    )
    assert any("log_format" in warning for warning in result["warnings"])
