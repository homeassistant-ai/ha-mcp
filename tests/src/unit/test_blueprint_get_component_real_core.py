"""``ha_manage_blueprints`` reads a blueprint's body through the component.

Core's ``blueprint/list`` returns metadata only, so ``action="get"`` serves the
blueprint Core loaded through the component's ``blueprint_yaml``. A blueprint
Core could not load, or a component without that command, falls back to the
file, which the component's ``blueprint_get`` reads; Core's row alone (its
metadata, or its load error) is served when nothing can: no component, a file
it cannot read, a dropped command or socket.
The blueprint is a file Core's ``automation`` integration loads from the test's
own config directory.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools.websocket_api import system
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ha_mcp.tools import blueprint_sources, tools_blueprints
from ha_mcp.tools.blueprint_sources import COMPONENT_BODY_WARNING
from ha_mcp.tools.component_api import invalidate_caps
from ha_mcp.tools.tools_blueprints import BlueprintTools

from ._client_spies import sent_commands
from ._component_frames import pooled

_PATH = "user/motion.yaml"
_BLUEPRINT_GET = "ha_mcp_tools/blueprint_get"
_BLUEPRINT_YAML = "ha_mcp_tools/blueprint_yaml"
_MOTION = (
    "blueprint:\n"
    "  name: Motion Light\n"
    "  domain: automation\n"
    "  input:\n"
    "    motion_sensor:\n"
    "      name: Motion Sensor\n"
    "triggers:\n"
    "  - trigger: state\n"
    "    entity_id: !input motion_sensor\n"
    "    to: 'on'\n"
    "actions:\n"
    "  - action: light.turn_on\n"
)


def _write(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


@pytest.fixture
async def blueprint(hass: HomeAssistant) -> Path:
    """``user/motion.yaml``, installed where Core's automation integration reads it."""
    target = Path(hass.config.path("blueprints", "automation", _PATH))
    await hass.async_add_executor_job(_write, target, _MOTION.encode())
    assert await async_setup_component(hass, "automation", {})
    return target


async def _get(client: HomeAssistantClient) -> dict[str, Any]:
    result: dict[str, Any] = await BlueprintTools(client).ha_manage_blueprints(
        action="get", path=_PATH, domain="automation"
    )
    return result


def _body_warned(result: dict[str, Any]) -> bool:
    return COMPONENT_BODY_WARNING in result.get("warnings", [])


def _file_warned(result: dict[str, Any]) -> bool:
    """The file was served for a blueprint Core has loaded."""
    return any(
        "not the blueprint Home Assistant has loaded" in warning
        for warning in result.get("warnings", [])
    )


async def _rewritten_after_core_loaded_it(
    hass: HomeAssistant, client: HomeAssistantClient, blueprint: Path, content: bytes
) -> None:
    """Core lists the blueprint, then its file changes: Core keeps the
    blueprint it loaded until blueprints are reloaded."""
    await BlueprintTools(client).ha_manage_blueprints(
        action="list", domain="automation"
    )
    await hass.async_add_executor_job(_write, blueprint, content)


async def _reloaded(hass: HomeAssistant) -> None:
    """What the automation reload service does to Core's blueprints."""
    await hass.data["blueprint"]["automation"].async_reset_cache()


@pytest.fixture
def without_blueprint_yaml(monkeypatch: pytest.MonkeyPatch) -> None:
    """A component that does not advertise ``blueprint_yaml``, as one that
    predates it: the server never asks for an unadvertised command."""
    monkeypatch.setattr(
        system,
        "CAPABILITIES",
        [name for name in system.CAPABILITIES if name != "blueprint_yaml"],
    )


async def test_get_returns_the_blueprint_core_loaded(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, blueprint: Path
) -> None:
    socket = await pooled(component_core_client)

    with sent_commands(socket) as sent:
        result = await _get(component_core_client)

    data = result["data"]
    loaded = await hass.data["blueprint"]["automation"].async_get_blueprint(_PATH)
    assert data["metadata"]["name"] == "Motion Light"
    assert data["metadata"]["input"]["motion_sensor"]["name"] == "Motion Sensor"
    assert data["config"]["triggers"][0]["entity_id"] == {"__input__": "motion_sensor"}
    assert data["config"]["actions"] == [{"action": "light.turn_on"}]
    assert (data["yaml"], data["yaml_source"]) == (loaded.yaml(), "core")
    assert "warnings" not in result
    commands = [c.args[0] for c in sent.call_args_list]
    assert _BLUEPRINT_YAML in commands
    assert _BLUEPRINT_GET not in commands


async def test_a_file_edited_since_core_loaded_it_is_served_as_core_runs_it(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, blueprint: Path
) -> None:
    """The metadata and the body describe one blueprint, the one everything
    built on it runs, until a reload loads the edit."""
    edited = _MOTION.replace("Motion Light", "Edited Light")
    await _rewritten_after_core_loaded_it(
        hass, component_core_client, blueprint, edited.encode()
    )

    before = (await _get(component_core_client))["data"]
    await _reloaded(hass)
    after = (await _get(component_core_client))["data"]

    assert before["metadata"]["name"] == "Motion Light"
    assert before["config"]["blueprint"]["name"] == "Motion Light"
    assert "Edited Light" not in before["yaml"]
    assert after["metadata"]["name"] == "Edited Light"
    assert after["config"]["blueprint"]["name"] == "Edited Light"


async def test_a_component_without_blueprint_yaml_reads_the_file(
    component_core_client: HomeAssistantClient,
    blueprint: Path,
    without_blueprint_yaml: None,
) -> None:
    result = await _get(component_core_client)

    data = result["data"]
    assert data["metadata"]["name"] == "Motion Light"
    assert data["config"]["actions"] == [{"action": "light.turn_on"}]
    assert (data["yaml"], data["yaml_source"]) == (_MOTION, "component")
    assert _file_warned(result)


async def test_a_failed_blueprint_yaml_call_serves_the_file_and_says_so(
    component_core_client: HomeAssistantClient, blueprint: Path
) -> None:
    """A component whose call fails counts as one without the command."""
    ask = tools_blueprints.ask_component

    async def failing(client: Any, command: str, **params: Any) -> Any:
        if command == "blueprint_yaml":
            raise HomeAssistantConnectionError("socket closed")
        return await ask(client, command, **params)

    with patch.object(tools_blueprints, "ask_component", failing):
        result = await _get(component_core_client)

    assert result["data"]["yaml_source"] == "component"
    assert _file_warned(result)


async def test_without_the_component_get_serves_metadata_without_a_warning(
    core_client: HomeAssistantClient, blueprint: Path
) -> None:
    """No component: nothing could read the body, and that is no fault to
    report."""
    socket = await pooled(core_client)

    with sent_commands(socket) as sent:
        result = await _get(core_client)

    data = result["data"]
    assert data["metadata"]["name"] == "Motion Light"
    assert "config" not in data
    assert "yaml" not in data
    assert not _body_warned(result)
    assert not _file_warned(result)
    assert _BLUEPRINT_GET not in [c.args[0] for c in sent.call_args_list]


async def test_a_file_the_component_cannot_read_is_reported_not_silent(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, blueprint: Path
) -> None:
    """Core's error only, as without the component, but the response says the
    component could not read the body (#1813)."""
    await _rewritten_after_core_loaded_it(
        hass, component_core_client, blueprint, b"blueprint:\n  name: \xff\xfe\n"
    )
    await _reloaded(hass)

    result = await _get(component_core_client)

    assert result["data"]["error"]
    assert "config" not in result["data"]
    assert "yaml" not in result["data"]
    assert _body_warned(result)


async def test_text_that_does_not_parse_is_still_returned(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, blueprint: Path
) -> None:
    """The text is what a caller needs to repair the file and save it back."""
    await _rewritten_after_core_loaded_it(
        hass, component_core_client, blueprint, b"blueprint: [unclosed\n"
    )
    await _reloaded(hass)

    result = await _get(component_core_client)

    data = result["data"]
    assert (data["yaml"], data["yaml_source"]) == (
        "blueprint: [unclosed\n",
        "component",
    )
    assert "config" not in data
    assert not _body_warned(result)
    # Core loaded nothing, so the file is the only copy there is.
    assert not _file_warned(result)


async def test_a_command_core_no_longer_knows_drops_the_cached_capabilities(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    blueprint: Path,
    monkeypatch: pytest.MonkeyPatch,
    without_blueprint_yaml: None,
) -> None:
    """A component downgraded since the probe: metadata only, and the next
    call probes again instead of asking for the command on stale caps."""
    assert "config" in (await _get(component_core_client))["data"]
    monkeypatch.delitem(hass.data["websocket_api"], _BLUEPRINT_GET)

    with patch.object(
        blueprint_sources, "invalidate_caps", wraps=invalidate_caps
    ) as invalidate:
        result = await _get(component_core_client)

    assert result["data"]["metadata"]["name"] == "Motion Light"
    assert "config" not in result["data"]
    invalidate.assert_called_once_with(component_core_client)


async def test_a_body_read_that_times_out_serves_metadata(
    component_core_client: HomeAssistantClient,
    blueprint: Path,
    without_blueprint_yaml: None,
) -> None:
    with patch.object(
        blueprint_sources,
        "get_websocket_client",
        AsyncMock(side_effect=HomeAssistantCommandTimeout("timeout")),
    ):
        result = await _get(component_core_client)

    assert result["data"]["metadata"]["name"] == "Motion Light"
    assert "config" not in result["data"]


async def test_a_body_read_without_a_socket_serves_metadata(
    component_core_client: HomeAssistantClient,
    blueprint: Path,
    without_blueprint_yaml: None,
) -> None:
    """Without Core's copy there is no other full-body read, so a dropped
    socket leaves the metadata already fetched rather than failing the call."""
    with patch.object(
        blueprint_sources,
        "get_websocket_client",
        AsyncMock(side_effect=HomeAssistantConnectionError("socket closed")),
    ):
        result = await _get(component_core_client)

    assert result["data"]["metadata"]["name"] == "Motion Light"
    assert "config" not in result["data"]


async def test_listing_blueprints_asks_the_component_only_for_the_domains(
    component_core_client: HomeAssistantClient, blueprint: Path
) -> None:
    socket = await pooled(component_core_client)

    with sent_commands(socket) as sent:
        result = await BlueprintTools(component_core_client).ha_manage_blueprints(
            action="list", domain="automation"
        )

    assert _PATH in [b["path"] for b in result["data"]["blueprints"]]
    assert [
        c.args[0]
        for c in sent.call_args_list
        if str(c.args[0]).startswith("ha_mcp_tools/")
        and c.args[0] != "ha_mcp_tools/info"
    ] == ["ha_mcp_tools/blueprint_domains"]
