"""The component's blueprint checks on a real ``hass``: Core's own verdict on a
blueprint before it is saved, Core's own list of the entities built on one, and
the domains Core keeps blueprint stores for.

Core's ``blueprint/save`` does not run the compatibility check
``blueprint/import`` reports, and ``search/related`` has no lookup for template
blueprints; both answers come from Core's blueprint and integration code here.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools.blueprint_checks import (
    WS_BLUEPRINT_CONSUMERS,
    WS_BLUEPRINT_DOMAINS,
    WS_BLUEPRINT_VALIDATE,
)

from ._blueprint_actions_core import (
    BARE_YAML,
    FUTURE,
    INVERTED,
    set_up_template_consumer,
)
from ._component_core import ws_result


async def _validate(ws: MockHAClientWebSocket, yaml_text: str) -> Any:
    return await ws_result(
        ws, WS_BLUEPRINT_VALIDATE, domain="automation", yaml=yaml_text
    )


async def test_a_blueprint_for_a_newer_home_assistant_gets_cores_verdict(
    component_ws: MockHAClientWebSocket,
) -> None:
    result = await _validate(component_ws, FUTURE)

    assert result == {
        "validation_errors": ["Requires at least Home Assistant 9999.1.0"]
    }


async def test_a_blueprint_this_home_assistant_runs_has_no_errors(
    component_ws: MockHAClientWebSocket,
) -> None:
    result = await _validate(
        component_ws, BARE_YAML + "  homeassistant:\n    min_version: 2020.1.0\n"
    )

    assert result == {"validation_errors": None}


async def test_text_that_is_no_blueprint_gets_no_verdict(
    component_ws: MockHAClientWebSocket,
) -> None:
    """``blueprint/save`` reports why it is no blueprint; the check does not
    guess."""
    assert await _validate(component_ws, "not: [a blueprint") == {
        "validation_errors": None
    }


async def test_the_template_entities_built_on_a_blueprint_are_listed(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """``search/related`` cannot answer for a template blueprint."""
    await set_up_template_consumer(hass)

    result = await ws_result(
        component_ws, WS_BLUEPRINT_CONSUMERS, domain="template", path=INVERTED
    )

    assert result == {"entity_ids": ["binary_sensor.door_closed"]}


async def test_a_domain_without_a_consumer_lookup_is_unknown_not_unused(
    component_ws: MockHAClientWebSocket,
) -> None:
    result = await ws_result(
        component_ws, WS_BLUEPRINT_CONSUMERS, domain="light", path=INVERTED
    )

    assert result == {"entity_ids": None}


async def test_the_domains_are_the_blueprint_stores_core_keeps(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """Core's ``blueprint/*`` commands look a domain up in the same dict."""
    await set_up_template_consumer(hass)

    result = await ws_result(component_ws, WS_BLUEPRINT_DOMAINS)

    assert "template" in result["domains"]
    assert result == {"domains": sorted(hass.data["blueprint"])}
