"""What ``ha_report_issue`` reads about the component, from the real component.

The report runs on the server's own client against a real ``hass``: the
version comes from Core's copy of the component's manifest, the entry lines
and the repair issues from the component's diagnostics file. A name or shape
drift between that file and the report fails here.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components import ha_mcp_tools
from custom_components.ha_mcp_tools import diagnostics
from custom_components.ha_mcp_tools.const import (
    BUNDLED_SERVER_VERSION,
    COMPONENT_VERSION,
    DOMAIN,
    ISSUE_PACKAGE_FAILED,
)
from custom_components.ha_mcp_tools.embedded_server import (
    EmbeddedServerError,
    EmbeddedServerManager,
)

# Bound before the autouse ``embedded_server`` fixture replaces the module
# attribute.
from custom_components.ha_mcp_tools.embedded_setup import async_bring_up_server
from ha_mcp.client.rest_client import HomeAssistantClient

from ._core_setup import set_up_tools_entry
from ._report_issue import report_issue, report_line
from ._server_entry import add_server_entry, replace_server, set_up


@pytest.fixture(autouse=True)
def embedded_server(monkeypatch: pytest.MonkeyPatch) -> None:
    replace_server(monkeypatch)


@pytest.fixture(autouse=True)
async def reporting(hass: HomeAssistant) -> None:
    """``config`` answers the report's ``config_entries/get``, ``diagnostics``
    serves the component's file."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "diagnostics", {})


async def test_the_version_is_the_manifest_core_runs(
    core_client: HomeAssistantClient,
) -> None:
    """Core's manifest names it whatever the component answers; here it
    answers nothing."""
    report = await report_issue(core_client)

    assert report_line(report, "Custom Component") == COMPONENT_VERSION


async def test_a_disabled_entry_says_who_disabled_it(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """``not_loaded`` alone reads like a fault."""
    await set_up_tools_entry(hass)
    server = add_server_entry(hass)
    await hass.config_entries.async_set_disabled_by(
        server.entry_id, ConfigEntryDisabler.USER
    )

    report = await report_issue(core_client)

    assert report_line(report, "File & YAML Tools entry") == (
        "added (entry_type=tools, state=loaded)"
    )
    assert report_line(report, "In-process Server entry").startswith(
        "added (entry_type=server, state=not_loaded, disabled_by=user)"
    )


async def test_a_loaded_entry_still_shows_its_failed_server(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that fails to start leaves its entry ``loaded``. The entry's
    state alone would report it as healthy."""
    entry = add_server_entry(hass, options={"webhook_auth": "ha_auth"})
    assert await set_up(hass, entry)
    monkeypatch.setattr(
        EmbeddedServerManager,
        "async_start",
        AsyncMock(side_effect=EmbeddedServerError("wheel unreadable", kind="package")),
    )
    await async_bring_up_server(hass, entry)

    report = await report_issue(core_client)

    line = report_line(report, "In-process Server entry")
    assert line.startswith("added (entry_type=server, state=loaded)")
    for fact in (
        "running=false",
        f"expected_server_version={BUNDLED_SERVER_VERSION}",
        "webhook_auth=ha_auth",
        "wheel unreadable",
    ):
        assert fact in line
    assert f"issue_id={ISSUE_PACKAGE_FAILED}" in report_line(
        report, "Component repairs"
    )


async def test_a_repair_issue_keeps_every_field_core_serves(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await set_up_tools_entry(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        "override_removed",
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="override_removed",
        translation_placeholders={"version": "9.9.9"},
    )
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "override_removed")
    assert issue is not None

    line = report_line(await report_issue(core_client), "Component repairs")

    assert "9.9.9" in line
    assert not [
        key
        for key, value in issue.to_json().items()
        if value is not None and f"{key}=" not in line
    ]


async def test_an_older_components_file_gets_the_reason_from_core(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """A released component lists its entries without ``reason``; Core's rows
    carry it for each of them."""
    current = diagnostics.async_get_config_entry_diagnostics

    async def released(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
        summary = await current(hass, entry)
        for listed in summary["entries"]:
            del listed["reason"]
        return summary

    refuse = AsyncMock(side_effect=ConfigEntryError("port taken"))
    with patch.object(diagnostics, "async_get_config_entry_diagnostics", released):
        await set_up_tools_entry(hass)
        with patch.object(ha_mcp_tools, "async_setup_entry", refuse):
            assert not await set_up(hass, add_server_entry(hass))
        report = await report_issue(core_client)

    assert report_line(report, "File & YAML Tools entry") == (
        "added (entry_type=tools, state=loaded)"
    )
    assert report_line(report, "In-process Server entry").startswith(
        "added (entry_type=server, state=setup_error, reason=port taken)"
    )


async def test_a_reason_that_is_gone_in_the_file_is_not_reported(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's rows are read first; an entry can recover before the file is."""
    current = diagnostics.async_get_config_entry_diagnostics

    async def recovered(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
        summary = await current(hass, entry)
        for listed in summary["entries"]:
            listed |= {"state": "loaded", "reason": None}
        return summary

    refuse = AsyncMock(side_effect=ConfigEntryError("port taken"))
    with patch.object(diagnostics, "async_get_config_entry_diagnostics", recovered):
        await set_up_tools_entry(hass)
        with patch.object(ha_mcp_tools, "async_setup_entry", refuse):
            assert not await set_up(hass, add_server_entry(hass))
        report = await report_issue(core_client)

    assert report_line(report, "In-process Server entry").startswith(
        "added (entry_type=server, state=loaded)"
    )


async def test_a_field_the_component_adds_reaches_the_report(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """A list of the known fields would drop what the next component reports."""
    current = diagnostics.async_get_config_entry_diagnostics

    async def newer(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
        summary = await current(hass, entry)
        summary["entries"][0]["since"] = "noon"
        summary["server"]["sessions"] = 3
        return summary

    with patch.object(diagnostics, "async_get_config_entry_diagnostics", newer):
        # Core keeps the function it finds when the component is set up.
        assert await set_up(hass, add_server_entry(hass))
        report = await report_issue(core_client)

    line = report_line(report, "In-process Server entry")
    assert "since=noon" in line
    assert "sessions=3" in line
