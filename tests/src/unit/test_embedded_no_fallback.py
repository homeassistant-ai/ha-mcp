"""The route for installs without the component runs only when no component
answers, on an app or standalone server.

An installed component that is outdated or fails a command is the tool's
error, unless ``legacy_component_fallback`` is on; the embedded server runs
inside the component and ignores that setting.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from homeassistant.components import websocket_api
from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.ha_mcp_tools import core_contract as component_contract
from custom_components.ha_mcp_tools.websocket_api.constants import CAPABILITIES
from ha_mcp import config
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.errors import ErrorCode, create_error_response
from ha_mcp.tools.component_advice import (
    COMPONENT_VIA_MARKETPLACE,
    component_unusable_warning,
)
from ha_mcp.tools.component_api import (
    REQUIRED_CAPABILITIES,
    get_component_caps,
)
from ha_mcp.tools.component_registries import core_registry_list_reply
from ha_mcp.tools.core_contract import core_contract
from ha_mcp.tools.entity_registry_reads import WS_ENTITY_ENRICH
from ha_mcp.tools.helpers import raise_tool_error
from ha_mcp.tools.tools_entities import EntityTools

from ..e2e.utilities.component_path import component_fallback_warnings
from ._command_faults import before_handling, dropped_on, pooled_socket
from ._component_frames import BOTH_SETTINGS, older_component
from ._tool_errors import rejected_call_body

pytestmark = pytest.mark.usefixtures("core_registries", "exposed_lamp")

_EXPOSED = {"light.lamp": {"conversation": True}}


@pytest.fixture
def exposed_lamp(hass: HomeAssistant, core_registries: None) -> None:
    """One exposed entity, so the listing asks the component for its names."""
    async_expose_entity(hass, "conversation", "light.lamp", True)


def _refused(msg: dict[str, Any]) -> None:
    raise HomeAssistantError("names unavailable")


async def _listing(client: HomeAssistantClient) -> dict[str, Any]:
    result: dict[str, Any] = await EntityTools(client).ha_get_entity()
    return result


def _says_to_update_or_install(error: dict[str, Any]) -> bool:
    """Whether the error's message or suggestions send the user to update or
    install the component, which the embedded server ships inside."""
    texts = [error["message"], error.get("suggestion", "")]
    texts += error.get("suggestions", [])
    return any(re.search(r"\b(update|install)\b", text, re.I) for text in texts)


async def test_a_refused_command_is_the_components_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with before_handling(hass, WS_ENTITY_ENRICH, _refused):
        body = await rejected_call_body(_listing(component_core_client))

    assert "names unavailable" in body["error"]["message"]
    assert body["component_path"] == WS_ENTITY_ENRICH


async def test_a_command_left_without_an_answer_is_an_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    socket = await pooled_socket(component_core_client)

    with dropped_on(hass, WS_ENTITY_ENRICH, socket):
        body = await rejected_call_body(_listing(component_core_client))

    assert body["component_path"] == WS_ENTITY_ENRICH


@pytest.mark.parametrize(
    "answering", ["entity_aliases", "registry_lookup"], ids=["absent", "a_list"]
)
@BOTH_SETTINGS
async def test_an_answer_without_its_entities_is_a_component_failure(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    fallback: bool,
    answering: str,
) -> None:
    """Another command of the component answers: one without ``entities``, one
    with a list there instead of the map by entity ID."""
    commands = hass.data[websocket_api.DOMAIN]
    other_handler, _ = commands[f"ha_mcp_tools/{answering}"]
    _, schema = commands[WS_ENTITY_ENRICH]
    monkeypatch.setitem(commands, WS_ENTITY_ENRICH, (other_handler, schema))

    if fallback:
        result = await _listing(component_core_client)
        assert result["exposed_entities"] == _EXPOSED
        assert "entity_info" not in result
        assert len(result["warnings"]) == 1
        return
    body = await rejected_call_body(_listing(component_core_client))
    assert body["error"]["code"] == "COMPONENT_COMMAND_FAILED"
    assert body["component_path"] == WS_ENTITY_ENRICH


@pytest.mark.parametrize("server", ["standalone", "embedded"])
async def test_an_outdated_component_is_told_to_update_unless_the_server_ships_in_it(
    request: pytest.FixtureRequest,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
) -> None:
    """An external server tells the user to update an older component; the
    embedded server ships inside the component, so it says to report it."""
    if server == "embedded":
        request.getfixturevalue("embedded")
    older_component(monkeypatch, "entity_enrich")

    body = await rejected_call_body(_listing(component_core_client))

    assert body["error"]["code"] == "COMPONENT_OUTDATED"
    assert body["capability"] == "entity_enrich"
    assert _says_to_update_or_install(body["error"]) is (server == "standalone")


@pytest.mark.parametrize("server", ["standalone", "embedded"])
async def test_a_tools_fallback_does_not_go_unnoticed_on_an_embedded_lane(
    request: pytest.FixtureRequest,
    component_core_client: HomeAssistantClient,
    server: str,
) -> None:
    """The E2E check that a tool skipped its component path reads the warning
    the server gives a read without the component's part, on either server."""
    if server == "embedded":
        request.getfixturevalue("embedded")
    caps = await get_component_caps(component_core_client)
    warning = component_unusable_warning(caps, "the entity names are unavailable")

    assert component_fallback_warnings({"warnings": [warning]}) == [warning]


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
        older_component(monkeypatch, "entity_enrich")

    with before_handling(hass, WS_ENTITY_ENRICH, _refused):
        result = await _listing(component_core_client)

    assert result["exposed_entities"] == _EXPOSED
    assert "entity_info" not in result
    (warning,) = result["warnings"]
    assert f"Update it {COMPONENT_VIA_MARKETPLACE}" in warning


@pytest.mark.legacy_component_fallback
@pytest.mark.usefixtures("embedded")
async def test_the_embedded_server_ignores_the_setting(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with before_handling(hass, WS_ENTITY_ENRICH, _refused):
        body = await rejected_call_body(_listing(component_core_client))

    assert body["component_path"] == WS_ENTITY_ENRICH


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

    assert result["exposed_entities"] == _EXPOSED
    (warning,) = result["warnings"]
    assert f"install it {COMPONENT_VIA_MARKETPLACE}" in warning


@pytest.mark.usefixtures("embedded")
async def test_the_embedded_server_without_a_component_answer_fails(
    core_client: HomeAssistantClient,
) -> None:
    body = await rejected_call_body(_listing(core_client))

    assert body["error"]["code"] == "COMPONENT_COMMAND_FAILED"
    assert body["component_path"] == "ha_mcp_tools/info"
    assert not _says_to_update_or_install(body["error"])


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
async def test_guard_fails_a_test_whose_embedded_error_says_to_update_the_component(
    embedded_advice_guard: Any, embedded_component_advice: list[str]
) -> None:
    """An error built in the embedded server that tells the user to update
    the component it ships inside fails the test."""
    with pytest.raises(ToolError):
        raise_tool_error(
            create_error_response(
                ErrorCode.COMPONENT_OUTDATED,
                "Update the ha_mcp_tools component via the Marketplace",
            )
        )

    assert len(embedded_component_advice) == 1
    with pytest.raises(pytest.fail.Exception, match="ships inside the ha_mcp_tools"):
        embedded_advice_guard.check()
    embedded_component_advice.clear()


@pytest.mark.usefixtures("embedded")
async def test_a_no_component_only_path_raises_in_the_embedded_server(
    core_client: HomeAssistantClient,
) -> None:
    body = await rejected_call_body(core_registry_list_reply(core_client, "label"))

    assert body["error"]["code"] == "COMPONENT_COMMAND_FAILED"
    assert body["component_path"] == (
        "ha_mcp.tools.component_registries.core_registry_list_reply"
    )
    assert not _says_to_update_or_install(body["error"])


@pytest.mark.usefixtures("embedded")
async def test_a_failing_contract_bridge_in_the_embedded_server_says_to_report_it(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The embedded server ships inside the component, so a bridge that fails
    there is never put down to a missing or older component."""
    with before_handling(hass, component_contract.COMMAND, _refused):
        body = await rejected_call_body(
            core_contract(component_core_client, "energy/save_prefs", {})
        )

    assert "names unavailable" in body["error"]["message"]
    assert "ha_report_issue" in body["error"]["message"]
    assert not _says_to_update_or_install(body["error"])
