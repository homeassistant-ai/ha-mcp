"""Enforce mode refuses an entity's related items when one of them is hidden."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_entities import EntityTools
from ha_mcp.visibility.model import VisibilityConfig

from .._core_llm_tools import since_2027_1
from .._llm_api_helpers import set_up_core_apis
from ._chained_enforcement import _ChainedEnforcement, _returns, make_context
from ._visibility_core import enforce_hiding, error_code, register_entity

LAMP = "light.kitchen"


@since_2027_1
async def test_a_hidden_automation_is_not_named_as_a_user_of_a_visible_lamp(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    for domain in ("config", "search"):
        assert await async_setup_component(hass, domain, {})
    await set_up_core_apis(hass)
    register_entity(hass, entity_registry, LAMP, "1", "demo")
    automation = {
        "id": "private",
        "alias": "Private",
        "triggers": [{"trigger": "event", "event_type": "test"}],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": LAMP}}],
    }
    assert await async_setup_component(hass, "automation", {"automation": automation})
    enforce_hiding(set_config, "automation.private")
    arguments = {"entity_id": LAMP, "related_type": "all"}
    answer = await EntityTools(component_core_client).ha_get_entity(**arguments)
    assert "automation.private" in answer["related_items"]["automation"]["results"]
    result = SimpleNamespace(
        content=[SimpleNamespace(type="text", text=json.dumps(answer))],
        structured_content=answer,
    )

    with pytest.raises(ToolError) as exc:
        await _ChainedEnforcement(lambda: component_core_client).on_call_tool(
            make_context("ha_get_entity", arguments), _returns(result)
        )

    assert error_code(exc) == "ENTITY_VISIBILITY_ENFORCED"
