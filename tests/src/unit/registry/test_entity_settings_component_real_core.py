"""What the component tells ha_get_entity and ha_set_entity about an entity's
settings that no Core command does, on a real ``hass``: the exposure Core stores
for an entity without a registry entry, and the verdict of Core's own settings
tool on sensor options.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.homeassistant import exposed_entities as core_exposed
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_entities import EntityTools

from .._tool_errors import rejected_call_body
from ._entity_tools_core import stored_entry

pytestmark = pytest.mark.usefixtures("core_registries")


@pytest.fixture
async def tools(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> EntityTools:
    # Serves Core's own settings tool.
    assert await async_setup_component(hass, "llm", {})
    return EntityTools(component_core_client)


@pytest.mark.parametrize("state", ["40", None], ids=["with-state", "without-state"])
async def test_a_stored_not_exposed_is_read_back(
    hass: HomeAssistant, tools: EntityTools, state: str | None
) -> None:
    """Core's exposure list leaves it out, so the entity read as never set, or,
    without a state, as not found."""
    hass.states.async_set("humidifier.hygrostat", "40")
    await tools.ha_set_entity(
        entity_id="humidifier.hygrostat", expose_to={"conversation": False}
    )
    if state is None:
        hass.states.async_remove("humidifier.hygrostat")

    single = await tools.ha_get_entity(entity_id="humidifier.hygrostat")
    bulk = await tools.ha_get_entity(entity_id=["humidifier.hygrostat"])

    for row in (single, *bulk["unregistered_entities"]):
        assert row["options"] == {"conversation": {"should_expose": False}}
        assert (row["exposed_to"], row["is_exposed_anywhere"]) == ({}, False)


@pytest.mark.parametrize(
    "sent", ["Light.Quiet", ["Light.Quiet", "light.other"]], ids=["id", "list"]
)
async def test_an_entity_nothing_is_stored_for_is_not_found_until_it_is_exposed(
    hass: HomeAssistant, tools: EntityTools, sent: str | list[str]
) -> None:
    """Core knows no settings of it; the answer names the tool that reads its
    state, and an exposure can still be written."""
    hass.states.async_set("light.quiet", "off")
    hass.states.async_set("light.other", "off")

    body = await rejected_call_body(tools.ha_get_entity(entity_id="light.quiet"))
    # The second read, in the list below, shows the first one stored nothing.
    bulk = await tools.ha_get_entity(entity_id=["light.quiet", "light.typo"])
    errors = {row["entity_id"]: row["error"] for row in bulk["errors"]}
    await tools.ha_set_entity(entity_id=sent, expose_to={"cloud.alexa": True})
    read = await tools.ha_get_entity(entity_id="light.quiet")

    assert body["error"]["code"] == "ENTITY_NOT_FOUND"
    assert "ha_get_state" in body["error"]["details"]
    assert "ha_get_state" in errors["light.quiet"]
    assert errors["light.typo"] == "Entity not found"
    assert read["exposed_to"] == {"cloud.alexa": True}


async def test_unreadable_settings_fail_only_the_entities_without_an_entry(
    hass: HomeAssistant,
    tools: EntityTools,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registered entity's exposure is still written when Core's store of the
    others cannot be read."""
    desk = er.async_get(hass).async_get_or_create("light", "demo", "desk").entity_id
    hass.states.async_set("light.loose", "on")

    def unreadable(*_: Any) -> None:
        raise HomeAssistantError("store unreadable")

    monkeypatch.setattr(core_exposed, "async_get_entity_settings", unreadable)

    result = await tools.ha_set_entity(
        entity_id=[desk, "light.loose"], expose_to={"cloud.alexa": True}
    )

    assert [row["entity_id"] for row in result["succeeded"]] == [desk]
    [failed] = result["failed"]
    assert failed["entity_id"] == "light.loose"
    assert "store unreadable" in failed["error"]
    assert "{" not in failed["error"]
    assert failed["ha_error_code"] == "home_assistant_error"


@pytest.mark.parametrize(
    ("entity_id", "options"),
    [
        # Core's own settings tool has the precision range and the domain.
        ("sensor.demo_temp", {"display_precision": -1}),
        ("Sensor.Demo_Temp", {"unit_of_measurement": "kWh"}),
        ("light.demo_temp", {"display_precision": 1}),
    ],
    ids=["precision", "mixed-case-id", "not-a-sensor"],
)
async def test_sensor_options_cores_settings_tool_refuses_are_not_stored(
    hass: HomeAssistant,
    tools: EntityTools,
    entity_registry: er.EntityRegistry,
    entity_id: str,
    options: dict[str, Any],
) -> None:
    """Core would store them unchecked and the entity would ignore them; the rest
    of the call is not written either."""
    domain = entity_id.lower().split(".")[0]
    entry = entity_registry.async_get_or_create(
        domain,
        "demo",
        "temp",
        original_device_class="temperature" if domain == "sensor" else None,
        unit_of_measurement="°C" if domain == "sensor" else None,
    )

    body = await rejected_call_body(
        tools.ha_set_entity(
            entity_id=entity_id, name="Renamed", options={"sensor": options}
        )
    )

    assert body["error"]["code"] == "VALIDATION_FAILED"
    stored = stored_entry(entity_registry, entry.entity_id)
    assert "sensor" not in stored.options
    assert stored.name is None
