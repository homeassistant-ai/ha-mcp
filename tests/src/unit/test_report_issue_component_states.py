"""``ha_report_issue`` while the component is outdated, failing or refused.

Without ``legacy_component_fallback`` every other component-backed call fails
then. This one is how the user reports it, so it answers, says first what is
wrong with the component and fills its sections from what Core serves.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import bug_report_sources

from ._bug_report_core import JWT
from ._bug_report_core import write_error_log as write_error_log
from ._command_faults import before_handling, unanswered
from ._component_frames import BOTH_SETTINGS, component_system, older_component
from ._core_client import routed_client as routed_client
from ._report_issue import report_issue, report_line

pytestmark = pytest.mark.usefixtures("write_error_log")


def _fail(msg: dict[str, Any]) -> None:
    raise HomeAssistantError(f"backlog unreadable, token {JWT}")


def _component_warning(report: dict[str, Any]) -> str:
    """The warning about the component, which leads on every surface."""
    warning: str = report["warnings"][0]
    assert "ha_mcp_tools component" in warning
    assert report_line(report, "Component problem") == warning
    assert warning in report["issue_body"]
    return warning


@BOTH_SETTINGS
async def test_an_outdated_component_is_named_and_the_log_still_comes(
    fallback: bool,
    write_error_log: Callable[[str], None],
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``legacy_component_fallback`` silences no report of it either."""
    older_component(monkeypatch, "core_log_window")
    write_error_log("2026-12-12 ERROR (MainThread) [custom] THE_ERROR\n")

    report = await report_issue(component_core_client)

    assert "outdated" in _component_warning(report)
    assert "THE_ERROR" in report["core_error_log"]


@BOTH_SETTINGS
async def test_a_component_that_fails_the_read_is_named_and_the_log_still_comes(
    fallback: bool,
    write_error_log: Callable[[str], None],
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
) -> None:
    """Its own error is the evidence, scrubbed like the log."""
    write_error_log("2026-12-12 ERROR (MainThread) [custom] THE_ERROR\n")

    with before_handling(hass, "ha_mcp_tools/core_log_window", _fail):
        report = await report_issue(component_core_client)

    assert "THE_ERROR" in report["core_error_log"]
    assert "ha_mcp_tools" in report["core_error_log"].splitlines()[0]
    assert "eyJ" not in report["formatted_report"]
    if not fallback:
        assert "backlog unreadable" in _component_warning(report)
    else:
        assert "Component problem" not in report["formatted_report"]


async def test_a_component_that_never_answers_the_read_is_named(
    write_error_log: Callable[[str], None],
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_error_log("2026-12-12 ERROR (MainThread) [custom] THE_ERROR\n")

    async with unanswered(hass, "ha_mcp_tools/core_log_window", monkeypatch):
        report = await report_issue(component_core_client)

    assert "THE_ERROR" in report["core_error_log"]
    assert "failing" in _component_warning(report)


async def test_a_log_nobody_serves_names_both_reasons(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
) -> None:
    """A missing log file fails both reads of a working component too, so
    nothing blames it."""
    (tmp_path / "home-assistant.log").unlink()

    with before_handling(hass, "ha_mcp_tools/core_log_window", _fail):
        report = await report_issue(component_core_client)

    assert "404" in report["core_error_log"]
    assert "backlog unreadable" in report["core_error_log"]
    assert "eyJ" not in report["core_error_log"]
    assert "Component problem" not in report["formatted_report"]


async def test_a_log_served_on_the_second_try_blames_no_absent_component(
    write_error_log: Callable[[str], None],
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "home-assistant.log").unlink()
    second_read = bug_report_sources.core_api_log_window

    async def once_the_file_is_back(*args: Any) -> Any:
        write_error_log("2026-12-12 ERROR (MainThread) [custom] THE_ERROR\n")
        return await second_read(*args)

    monkeypatch.setattr(
        bug_report_sources, "core_api_log_window", once_the_file_is_back
    )

    report = await report_issue(core_client)

    assert "THE_ERROR" in report["core_error_log"]
    assert "Component problem" not in report["formatted_report"]


async def test_a_component_that_fails_its_handshake_is_named(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with before_handling(hass, "ha_mcp_tools/info", _fail):
        report = await report_issue(component_core_client)

    assert "failing" in _component_warning(report)

    repaired = await report_issue(component_core_client)

    assert "Component problem" not in repaired["formatted_report"]


@pytest.mark.parametrize("server", ["standalone", "embedded"])
@pytest.mark.parametrize("state", ["info", "core_log_window", "outdated"])
async def test_only_an_external_server_says_how_to_fix_the_component(
    request: pytest.FixtureRequest,
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    state: str,
) -> None:
    """The embedded server ships inside the component and starts with Home
    Assistant, so there is nothing to update or to wait for."""
    if server == "embedded":
        request.getfixturevalue("embedded")
    if state == "outdated":
        older_component(monkeypatch, "core_log_window")
        report = await report_issue(component_core_client)
    else:
        with before_handling(hass, f"ha_mcp_tools/{state}", _fail):
            report = await report_issue(component_core_client)

    warning = _component_warning(report)
    for advice in ("via the Marketplace", "try again"):
        assert (advice in warning) is (server == "standalone")
    if server == "embedded":
        logs = report["core_error_log"] + report["component_log"]
        assert "Marketplace" not in logs


async def test_a_handshake_nobody_answers_blames_no_component(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    no_component_paths: list[str],
) -> None:
    """Silence does not show that a component is installed."""
    async with unanswered(hass, "ha_mcp_tools/info", monkeypatch):
        report = await report_issue(component_core_client)

    assert "Component problem" not in report["formatted_report"]
    assert set(no_component_paths) == {
        "No-component path ha_mcp_tools/info",
        "No-component path capability core_log_window",
    }
    no_component_paths.clear()


async def test_a_newer_component_is_not_outdated(
    component_core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        component_system,
        "CAPABILITIES",
        [*component_system.CAPABILITIES, "next_release"],
    )

    report = await report_issue(component_core_client)

    assert "Component problem" not in report["formatted_report"]


# Core's closed socket keeps its heartbeat timer, as in
# test_a_rejected_token_is_marked_as_a_token_rejection.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_token_core_does_not_know_is_not_a_missing_right(
    core_client: HomeAssistantClient,
) -> None:
    client = HomeAssistantClient(
        base_url=core_client.base_url, token="not-a-token", verify_ssl=False
    )
    try:
        report = await report_issue(client)
    finally:
        await client.close()

    assert "administrator" not in report["formatted_report"]


async def test_a_token_without_admin_rights_is_named(
    component_core_client: HomeAssistantClient,
    read_only_client: HomeAssistantClient,
) -> None:
    """Core refuses the component's commands to it, which is neither an
    outdated nor a failing component."""
    report = await report_issue(read_only_client)

    assert "administrator" in _component_warning(report)


@pytest.mark.parametrize(
    "routed_client", ["component_core_client", "core_client"], indirect=True
)
async def test_without_a_fault_nothing_is_said(
    routed_client: HomeAssistantClient,
) -> None:
    """An absent component is the user's choice, not what went wrong."""
    report = await report_issue(routed_client)

    for surface in ("formatted_report", "issue_body"):
        assert "Component problem" not in report[surface]
    assert not [w for w in report.get("warnings", []) if "ha_mcp_tools" in w]
