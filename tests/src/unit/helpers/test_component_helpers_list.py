"""``ha_mcp_tools/helpers_list``: flow helpers from ``ConfigEntry.options``,
never ``entry.data``. The command runs through Core's WebSocket API
(``component_ws``).
"""

from __future__ import annotations

import json
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import MockHAClientWebSocket

from .._component_core import ws_result
from .._core_setup import write_secrets
from .._executor_spy import executor_jobs, jobs_from

_SECRET = "s3cr3thelperopt"


async def _helpers(ws: MockHAClientWebSocket, **params: Any) -> Any:
    return await ws_result(ws, "ha_mcp_tools/helpers_list", **params)


def _template_helper(hass: HomeAssistant, options: dict[str, Any]) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain="template",
        title="Sun Sensor",
        options=options,
        data={"api_key": "DATA_SECRET_XYZ"},
        entry_id="e1",
    )
    entry.add_to_hass(hass)
    return entry


def _flow(result: dict[str, Any]) -> dict[str, Any]:
    return next(h for h in result["helpers"] if h["kind"] == "flow")


async def test_flow_helper_options_are_listed_and_entry_data_never_sent(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
) -> None:
    """The entity bound to the entry supplies its current entity_id and name:
    a rename updates the registry, not the entry title."""
    options = {"state": "{{ is_state('sun.sun', 'above_horizon') }}"}
    entry = _template_helper(hass, options)
    sun = entity_registry.async_get_or_create(
        "binary_sensor",
        "template",
        "sun_up",
        suggested_object_id="sun_up",
        config_entry=entry,
    )
    entity_registry.async_update_entity(sun.entity_id, name="Sun Is Up")

    result = await _helpers(component_ws)

    rec = _flow(result)
    assert (rec["helper_type"], rec["entry_id"], rec["storage_id"]) == (
        "template",
        "e1",
        "e1",
    )
    assert (rec["entity_id"], rec["name"]) == ("binary_sensor.sun_up", "Sun Is Up")
    assert rec["options"] == options
    assert "DATA_SECRET_XYZ" not in json.dumps(result)
    assert "api_key" not in json.dumps(result)


async def test_flow_helper_options_holding_a_secret_are_redacted(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """Flow-helper options share ``config_entries``' exposure, and its scrub;
    secrets.yaml is read off the event loop."""
    write_secrets(hass, f"api_password: {_SECRET}\n")
    _template_helper(hass, {"token": _SECRET, "keep": "kept"})

    async with executor_jobs(hass) as spy:
        result = await _helpers(component_ws)

    assert _flow(result)["options"] == {"token": "**redacted**", "keep": "kept"}
    assert _SECRET not in json.dumps(result)
    assert jobs_from(spy, "secrets") == 1


async def test_without_secrets_yaml_flow_options_are_listed_as_they_are(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    _template_helper(hass, {"token": "plain"})

    result = await _helpers(component_ws)

    assert _flow(result)["options"] == {"token": "plain"}
    assert "secret_scrub_degraded" not in result


async def test_an_unreadable_secrets_yaml_is_signalled(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    write_secrets(hass, "{bad: yaml: [")
    _template_helper(hass, {"token": "x"})

    result = await _helpers(component_ws)

    assert result["secret_scrub_degraded"] is True


async def test_a_flow_helper_without_an_entity_is_named_by_its_title(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    MockConfigEntry(
        domain="group",
        title="Living Room Group",
        options={"entities": []},
        entry_id="e9",
    ).add_to_hass(hass)

    rec = _flow(await _helpers(component_ws))

    assert (rec["entity_id"], rec["name"]) == (None, "Living Room Group")


async def test_helper_types_selects_the_types_listed(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    _template_helper(hass, {"state": "x"})
    MockConfigEntry(domain="group", title="Hall", options={}).add_to_hass(hass)

    result = await _helpers(component_ws, helper_types=["template"])

    assert {r["helper_type"] for r in result["helpers"]} == {"template"}
    assert set(result["covered_types"]) >= {"template", "group", "utility_meter"}


async def test_a_zone_is_not_a_helper(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """Core's zone integration is a system one with its own Zones page."""
    assert await async_setup_component(hass, "zone", {})

    searched = await ws_result(
        component_ws, "ha_mcp_tools/search", query="home", search_types=["helper"]
    )

    assert searched["helpers"] == []
