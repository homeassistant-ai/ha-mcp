"""Cross-seam contract test for the ``server_entry`` capability.

A real ``hass`` holds the config entries; the server asks the component's own
``ha_mcp_tools/server_entry`` command over Core's WebSocket API. A drift
between how the component marks its server entry, what its command answers and
what the server reads from it fails here.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools.const import DOMAIN
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_api import ComponentDiscoveryError
from ha_mcp.tools.component_server_entry import component_server_entry

from ._command_faults import unanswered
from ._component_frames import BOTH_SETTINGS
from ._server_entry import add_server_entry


def _add_services_entry(hass: HomeAssistant) -> None:
    """The File & YAML Tools entry, which carries no ``entry_type``."""
    MockConfigEntry(domain=DOMAIN, data={}, options={}).add_to_hass(hass)


async def test_the_server_entry_is_told_from_the_services_entry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    _add_services_entry(hass)
    server_entry = add_server_entry(hass)

    assert await component_server_entry(component_core_client) == server_entry.entry_id


async def test_a_services_entry_alone_is_no_server_entry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    _add_services_entry(hass)

    assert await component_server_entry(component_core_client) is None


async def test_without_the_component_there_is_no_server_entry(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    assert await component_server_entry(core_client) is None


@BOTH_SETTINGS
async def test_a_component_that_does_not_answer_is_not_read_as_no_entry(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    fallback: bool,
) -> None:
    """``None`` would tell the owner to reinstall a running component."""
    add_server_entry(hass)

    async with unanswered(hass, "ha_mcp_tools/server_entry", monkeypatch):
        with pytest.raises((ToolError, ComponentDiscoveryError)):
            await component_server_entry(component_core_client)
