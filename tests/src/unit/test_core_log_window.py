"""File-backed Core log reads stay on the component and resume after appends."""

import asyncio
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.system_log.llm import LOG_QUERY_READ_LINES
from homeassistant.const import KEY_DATA_LOGGING_DISABLED_REASON
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT

from ..e2e.utilities.component_path import component_fallback_warnings
from ._error_log_core import call_logs, numbered_log, serve_log
from ._error_log_core import log_file as log_file
from ._log_tool_calls import set_up_core_logs
from ._tool_errors import error_body
from ._tools_addons_core import Supervisor
from ._tools_addons_core import core_supervisor as core_supervisor
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app


@pytest.mark.parametrize("source", ["system", "error_log"])
async def test_a_read_without_the_component_says_what_it_lacks(
    log_file: Path, hass: HomeAssistant, core_client: HomeAssistantClient, source: str
) -> None:
    await set_up_core_logs(hass)
    await serve_log(log_file, numbered_log(20))
    page = await call_logs(core_client, source=source, limit=2)
    assert page["success"]
    assert component_fallback_warnings(page)


@pytest.mark.parametrize(
    "arguments",
    [
        {"source": "error_log", "structured": True},
        {"source": "error_log", "level": "ERROR"},
        {"source": "error_log", "integration": "http"},
        {"source": "system", "integration": "http"},
        {
            "source": "error_log",
            "start_time": "2026-11-12T10:00:00+00:00",
            "end_time": "2026-11-12T10:05:00+00:00",
        },
    ],
)
async def test_reads_that_need_the_component_say_so_without_it(
    log_file: Path,
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    arguments: dict[str, Any],
) -> None:
    await set_up_core_logs(hass)
    await serve_log(log_file, numbered_log(20))
    with pytest.raises(ToolError) as refused:
        await call_logs(core_client, **arguments)
    error = error_body(refused)["error"]
    assert error["code"] == "COMPONENT_NOT_INSTALLED"
    # The advice is given once: in the message, not again as a suggestion.
    assert COMPONENT_INSTALL_HINT in error["message"]
    assert not re.search(r"\binstall\b", error["suggestion"], re.IGNORECASE)


async def test_journal_timeline_labels_both_apps_at_the_same_instant(
    component_core_client: HomeAssistantClient,
    core_supervisor: Supervisor,
) -> None:
    first = "2026-11-12 10:00:01.123+00:00"
    second = "2026-11-12 10:00:02.123+00:00"
    logs = {
        "app:one": f"untimestamped banner\n{first} exception\nframe one\n{second} later",
        "app:two": f"{first} other",
    }
    for name, text in logs.items():
        core_supervisor.reply(
            "GET", f"/addons/{name.removeprefix('app:')}/logs", text=text + "\n"
        )
    request = {
        "type": "ha_mcp_tools/log_time_window",
        "sources": list(logs),
        "start_time": first,
        "end_time": second,
        "limit": 1,
    }
    first_page = (await component_core_client.send_websocket_message(request))["result"]
    assert [(r["source"], r["message"]) for r in first_page["records"]] == [
        ("app:one", "exception\nframe one"),
        ("app:two", "other"),
    ]
    request["start_time"] = first_page["next_start_time"]
    last = (await component_core_client.send_websocket_message(request))["result"]
    assert [(r["source"], r["message"]) for r in last["records"]] == [
        ("app:one", "later")
    ]
    assert not last["has_more"]


async def test_a_journal_read_filled_by_an_earlier_record_names_its_source(
    component_core_client: HomeAssistantClient,
    core_supervisor: Supervisor,
) -> None:
    """The journal can hand a record's lines back after the record's own time."""
    request = {
        "type": "ha_mcp_tools/log_time_window",
        "sources": ["app:one", "app:two"],
        "start_time": "2026-11-12 10:00:01.124+00:00",
        "end_time": "2026-11-12 10:00:09.000+00:00",
        "limit": 5,
    }
    core_supervisor.reply(
        "GET",
        "/addons/one/logs",
        text="2026-11-12 10:00:01.123+00:00 long record\n"
        + "frame\n" * (LOG_QUERY_READ_LINES - 1),
    )
    core_supervisor.reply(
        "GET", "/addons/two/logs", text="2026-11-12 10:00:02.000+00:00 other\n"
    )
    page = (await component_core_client.send_websocket_message(request))["result"]
    assert [row["source"] for row in page["records"]] == ["app:two"]
    assert list(page["errors"]) == ["app:one"]


async def test_exact_window_pages_keep_timestamp_ties_and_tracebacks(
    log_file: Path, component_core_client: HomeAssistantClient
) -> None:
    first = "2026-11-12 10:00:01.123+00:00"
    second = "2026-11-12 10:00:02.123+00:00"
    await serve_log(
        log_file,
        f"{first} ERROR (MainThread) [a] first\nframe\n"
        f"{first} INFO (MainThread) [b] tied\n{second} INFO (MainThread) [b] second\n",
    )
    args = {"sources": ["core"], "start_time": first, "end_time": second, "limit": 1}
    with patch.object(
        component_core_client,
        "guarded_request",
        AsyncMock(wraps=component_core_client.guarded_request),
    ) as rest:
        page = await call_logs(component_core_client, **args)
        assert [row["source"] for row in page["records"]] == ["core", "core"]
        assert page["records"][0]["message"].endswith("first\nframe")
        args["start_time"] = page["next_start_time"]
        last = await call_logs(component_core_client, **args)
    assert not page.get("warnings") and not last.get("warnings")
    assert not any("/hassio/" in call.args[1] for call in rest.await_args_list)
    assert [row["message"].split()[-1] for row in last["records"]] == ["second"]
    assert not last["has_more"]


async def test_a_timeline_level_is_a_minimum_as_in_cores_log_tool(
    log_file: Path, component_core_client: HomeAssistantClient
) -> None:
    """A timeline asked for a level returns that level and above, not a refusal."""
    stamp = "2026-11-12 10:00:0{}.123+00:00"
    await serve_log(
        log_file,
        f"{stamp.format(1)} INFO (MainThread) [a] quiet\n"
        f"{stamp.format(2)} WARNING (MainThread) [a] loud\n"
        f"{stamp.format(3)} ERROR (MainThread) [a] louder\n",
    )

    page = await call_logs(
        component_core_client,
        sources=["core"],
        start_time=stamp.format(1),
        end_time=stamp.format(3),
        level="WARNING",
    )

    assert [row["message"].split()[-1] for row in page["records"]] == [
        "loud",
        "louder",
    ]


async def test_a_window_without_an_offset_is_home_assistants_local_time(
    log_file: Path, hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Window times without an offset are read in Home Assistant's time zone,
    as Core's own log tool reads them, not refused."""
    await hass.config.async_set_time_zone("America/New_York")
    await serve_log(
        log_file, "2026-11-12 10:00:01.123+00:00 INFO (MainThread) [a] found\n"
    )

    page = await call_logs(
        component_core_client,
        sources=["core"],
        start_time="2026-11-12T05:00:00",
        end_time="2026-11-12T05:00:05",
    )

    assert [row["message"].split()[-1] for row in page["records"]] == ["found"]


@pytest.mark.parametrize(
    ("window", "says"),
    [
        ({"end_time": "soon"}, "Invalid end_time"),
        ({"start_time": "soon"}, "Invalid start_time"),
        (
            {"end_time": "2026-11-12T04:00:00"},
            "start_time must not be after end_time",
        ),
        ({"end_time": None}, "required key not provided"),
    ],
)
async def test_an_unusable_window_gets_home_assistants_refusal(
    log_file: Path,
    component_core_client: HomeAssistantClient,
    window: dict[str, Any],
    says: str,
) -> None:
    """Core's log tool, or its schema validation, says what is wrong."""
    await serve_log(log_file, numbered_log(3))
    given = {
        "start_time": "2026-11-12T05:00:00",
        "end_time": "2026-11-12T05:00:05",
        **window,
    }

    with pytest.raises(ToolError, match=says):
        await call_logs(component_core_client, sources=["core"], **given)


async def test_a_removed_log_file_is_reported_with_the_systems_own_error(
    log_file: Path, component_core_client: HomeAssistantClient
) -> None:
    """A log file removed while Core runs is reported with the error the read
    got, not a description of our own."""
    first = "2026-11-12 10:00:01.123+00:00"
    await asyncio.to_thread(log_file.unlink)
    with pytest.raises(ToolError) as refused:
        await call_logs(
            component_core_client,
            sources=["core"],
            start_time=first,
            end_time="2026-11-12 10:00:02.123+00:00",
        )
    message = error_body(refused)["error"]["message"]
    assert log_file.name in message, message
    assert "No such file or directory" in message, message


async def test_appending_new_records_does_not_shift_the_second_page(
    log_file: Path, hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_core_logs(hass)
    await serve_log(log_file, numbered_log(450))
    with patch.object(
        component_core_client,
        "get_error_log",
        AsyncMock(wraps=component_core_client.get_error_log),
    ) as fallback:
        first = await call_logs(component_core_client, source="error_log", limit=1)
        with log_file.open("a", encoding="utf-8") as output:
            output.write(numbered_log(3))
        second = await call_logs(
            component_core_client,
            source="error_log",
            limit=1,
            offset=first["next_offset"],
        )
    assert first["log"].endswith("issue 449")
    assert second["log"].endswith("issue 448")
    assert not first.get("warnings")
    fallback.assert_not_awaited()


async def test_integration_read_keeps_its_whole_traceback(
    log_file: Path, hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_core_logs(hass)
    text = "2026-11-12 10:00:01.123+00:00 ERROR (MainThread) [homeassistant.components.logger] failed\nValueError: marker"
    await serve_log(log_file, text + "\n" + numbered_log(1))
    result = await call_logs(
        component_core_client, source="error_log", integration="logger"
    )
    assert result["log"] == text


async def test_integration_read_holds_the_lines_of_its_library(
    log_file: Path, hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """An integration's manifest names the loggers of the libraries it uses."""
    await set_up_core_logs(hass)
    line = "2026-11-12 10:00:01.123+00:00 ERROR (MainThread) [holidays.registry] failed"
    await serve_log(log_file, line + "\n" + numbered_log(1))
    result = await call_logs(
        component_core_client, source="error_log", integration="workday"
    )
    assert result["log"] == line


async def test_disabled_reason_reaches_the_tool_without_a_log_file(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    hass.data[KEY_DATA_LOGGING_DISABLED_REASON] = "environment"
    result = await call_logs(core_client, source="error_log")
    assert result["log_file_disabled_reason"] == "environment"
    assert result["warnings"]


async def test_summary_groups_a_core_logger_under_its_integration(
    log_file: Path, hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_core_logs(hass)
    await serve_log(
        log_file,
        "2026-11-12 10:00:01.123+00:00 ERROR (MainThread) [homeassistant.components.logger.child] failed\n",
    )
    result = await call_logs(component_core_client, source="error_log", structured=True)
    assert result["by_component"] == {
        "logger": {"total_occurrences": 1, "issue_count": 1}
    }


async def test_search_returns_recent_match_when_window_exceeds_byte_limit(
    log_file: Path, component_core_client: HomeAssistantClient
) -> None:
    line = "2026-11-12 10:00:01.123+00:00 DEBUG (MainThread) [load] " + "x" * 1024
    marker = "2026-11-12 10:00:02.123+00:00 WARNING (MainThread) [load] done"
    await serve_log(log_file, (line + "\n") * 1200 + marker + "\n")
    page = await call_logs(
        component_core_client, source="error_log", search="done", limit=1
    )
    assert page["log"] == marker
    assert page["has_more"]
    assert any("byte limit" in warning for warning in page["warnings"])


async def test_summary_credits_each_owner_of_a_shared_library_logger(
    log_file: Path,
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
) -> None:
    domains = ("homeassistant_connect_zbt2", "homeassistant_sky_connect")
    for domain in domains:
        assert await async_setup_component(hass, domain, {})
    await serve_log(
        log_file,
        "2026-11-12 10:00:01.123+00:00 ERROR (MainThread) [bellows.radio] failed\n",
    )
    result = await call_logs(component_core_client, source="error_log", structured=True)
    for domain in domains:
        assert result["by_component"][domain] == {
            "total_occurrences": 1,
            "issue_count": 1,
        }
    assert result["top_issues"][0]["count"] == 1


async def test_exact_file_window_marks_a_startup_banner_without_a_time(
    log_file: Path,
    component_core_client: HomeAssistantClient,
) -> None:
    stamp = "2026-11-12 10:00:01.123+00:00"
    await serve_log(
        log_file, f"startup banner\n{stamp} INFO (MainThread) [a] first\nframe\n"
    )
    result = await call_logs(
        component_core_client, source="error_log", start_time=stamp, end_time=stamp
    )
    assert result["log"].endswith("first\nframe")
    assert any("timestamp" in warning for warning in result["warnings"])
    plain = await call_logs(component_core_client, source="error_log", limit=10)
    assert "startup banner" in plain["log"]


async def test_byte_limited_exact_file_window_resumes_all_lines(
    log_file: Path,
    component_core_client: HomeAssistantClient,
) -> None:
    stamp = "2026-11-12 10:00:01.123+00:00"
    rows = [f"{stamp} INFO (MainThread) [a] {n} " + "x" * 2200 for n in range(480)]
    await serve_log(log_file, "\n".join(rows) + "\n")
    args = {"source": "error_log", "start_time": stamp, "end_time": stamp, "limit": 500}
    page = await call_logs(component_core_client, **args)
    assert page["has_more"]
    next_page = await call_logs(
        component_core_client, offset=page["next_offset"], **args
    )
    assert not next_page["has_more"]
    assert page["log"].splitlines() + next_page["log"].splitlines() == rows
