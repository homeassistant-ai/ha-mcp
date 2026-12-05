"""The route for installs without the component runs only when no component
answers, on an app or standalone server.

An installed component that is outdated or fails a command is the tool's
error, unless ``legacy_component_fallback`` is on; the embedded server runs
inside the component and ignores that setting.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.ha_mcp_tools.websocket_api.constants import CAPABILITIES
from ha_mcp import config
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_api import (
    COMPONENT_VIA_MARKETPLACE,
    REQUIRED_CAPABILITIES,
    read_component_version,
    read_info,
)
from ha_mcp.tools.component_registries import core_registry_list_reply
from ha_mcp.tools.core_contract import core_contract
from ha_mcp.tools.entity_exposure import WS_EXPOSURE
from ha_mcp.tools.tools_entities import EntityTools

from ._command_faults import before_handling, dropped_on, pooled_socket
from ._component_frames import older_component
from ._tool_errors import rejected_call_body

pytestmark = pytest.mark.usefixtures("core_registries")


@pytest.fixture
def embedded(core_client: HomeAssistantClient) -> Iterator[None]:
    """The server runs in-process, as the component's server entry starts it."""
    config.set_embedded_connection(core_client.base_url, core_client.token)
    try:
        yield
    finally:
        config.reset_embedded_connection()


def _refused(msg: dict[str, Any]) -> None:
    raise HomeAssistantError("exposure unavailable")


async def _listing(client: HomeAssistantClient) -> dict[str, Any]:
    result: dict[str, Any] = await EntityTools(client).ha_get_entity()
    return result


async def test_a_refused_command_is_the_components_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with before_handling(hass, WS_EXPOSURE, _refused):
        body = await rejected_call_body(_listing(component_core_client))

    assert "exposure unavailable" in body["error"]["message"]
    assert body["component_path"] == WS_EXPOSURE


async def test_a_command_left_without_an_answer_is_an_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    socket = await pooled_socket(component_core_client)

    with dropped_on(hass, WS_EXPOSURE, socket):
        body = await rejected_call_body(_listing(component_core_client))

    assert body["component_path"] == WS_EXPOSURE


@pytest.mark.parametrize("server", ["standalone", "embedded"])
async def test_an_outdated_component_is_told_to_update(
    request: pytest.FixtureRequest,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
) -> None:
    if server == "embedded":
        request.getfixturevalue("embedded")
    older_component(monkeypatch, "exposure")

    body = await rejected_call_body(_listing(component_core_client))

    assert body["error"]["code"] == "COMPONENT_OUTDATED"
    assert body["capability"] == "exposure"


@pytest.mark.usefixtures("embedded")
async def test_the_embedded_server_reads_no_info_for_a_report_without_raising(
    core_client: HomeAssistantClient,
) -> None:
    """A bug report still gets written when the component does not answer."""
    info = await read_info(core_client)

    assert info is None
    assert await read_component_version(core_client, info) is None


async def test_a_bridge_with_its_own_error_handler_keeps_the_outdated_code(
    component_core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    older_component(monkeypatch, "core_contract")

    body = await rejected_call_body(
        core_contract(component_core_client, "energy/save_prefs", {})
    )

    assert body["error"]["code"] == "COMPONENT_OUTDATED"


def test_the_server_requires_every_capability_the_component_advertises() -> None:
    """Server and component ship together, so a capability the component
    gains is one the server requires: the two lists change in one commit."""
    assert frozenset(CAPABILITIES) == REQUIRED_CAPABILITIES


async def test_a_component_lacking_a_capability_the_call_does_not_name_is_outdated(
    component_core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A component from before any capability is outdated for every call, so
    no tool serves an older component's answer as if it were current."""
    older_component(monkeypatch, "entity_enrich_full_name")

    body = await rejected_call_body(_listing(component_core_client))

    assert body["error"]["code"] == "COMPONENT_OUTDATED"


@pytest.mark.legacy_component_fallback
@pytest.mark.parametrize("component", ["refusing", "outdated"])
async def test_the_setting_sends_a_failing_or_outdated_component_to_core(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    component: str,
) -> None:
    if component == "outdated":
        older_component(monkeypatch, "exposure")

    with before_handling(hass, WS_EXPOSURE, _refused):
        result = await _listing(component_core_client)

    assert result["exposed_entities"] == {}
    assert "entity_info" not in result
    (warning,) = result["warnings"]
    assert f"Update it {COMPONENT_VIA_MARKETPLACE}" in warning


@pytest.mark.legacy_component_fallback
@pytest.mark.usefixtures("embedded")
async def test_the_embedded_server_ignores_the_setting(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with before_handling(hass, WS_EXPOSURE, _refused):
        body = await rejected_call_body(_listing(component_core_client))

    assert body["component_path"] == WS_EXPOSURE


@pytest.mark.parametrize("setting", [False, True], ids=["off", "on"])
async def test_without_a_component_the_listing_reads_core(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch, setting: bool
) -> None:
    monkeypatch.setenv("LEGACY_COMPONENT_FALLBACK", str(setting).lower())
    config.reset_global_settings()
    try:
        result = await _listing(core_client)
    finally:
        monkeypatch.delenv("LEGACY_COMPONENT_FALLBACK")
        config.reset_global_settings()

    assert result["exposed_entities"] == {}
    (warning,) = result["warnings"]
    assert f"Install it {COMPONENT_VIA_MARKETPLACE}" in warning


@pytest.mark.usefixtures("embedded")
async def test_the_embedded_server_without_a_component_answer_fails(
    core_client: HomeAssistantClient,
) -> None:
    body = await rejected_call_body(_listing(core_client))

    assert body["error"]["code"] == "COMPONENT_COMMAND_FAILED"
    assert body["component_path"] == "ha_mcp_tools/info"


async def test_guard_fails_a_test_that_took_a_no_component_path_with_the_component(
    component_core_client: HomeAssistantClient, no_component_guard: Any
) -> None:
    """A call into a path for installs without the component, while Core serves
    the component and the setting is off, fails the test."""
    await core_registry_list_reply(component_core_client, "label")

    assert no_component_guard.taken == [
        "No-component path ha_mcp.tools.component_registries.core_registry_list_reply"
    ]
    with pytest.raises(pytest.fail.Exception, match="ran while Home Assistant served"):
        no_component_guard.check()
    no_component_guard.taken.clear()


@pytest.mark.usefixtures("embedded")
async def test_a_no_component_only_path_raises_in_the_embedded_server(
    core_client: HomeAssistantClient,
) -> None:
    body = await rejected_call_body(core_registry_list_reply(core_client, "label"))

    assert body["error"]["code"] == "COMPONENT_COMMAND_FAILED"
    assert body["component_path"] == (
        "ha_mcp.tools.component_registries.core_registry_list_reply"
    )
