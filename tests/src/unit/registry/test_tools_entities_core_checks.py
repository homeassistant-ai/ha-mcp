"""ha_set_entity leaves a check to Core where Core makes it, and asks Core
where it does not: Core 2026.12's refusal of an unknown area, and the units
Core converts a sensor, a number and a weather entity to. Everything runs on a
real ``hass``.
"""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_entities import EntityTools

from .._entity_registry_core import core_client as core_client
from .._entity_registry_core import sent_types
from .._tool_errors import error_body, rejected_call_body


def _options(registry: er.EntityRegistry, entity_id: str) -> dict[str, Any]:
    entry = registry.async_get(entity_id)
    assert entry is not None
    return dict(entry.options)


async def test_core_refuses_an_unknown_area_itself(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    sent: AsyncMock,
) -> None:
    """Core's refusal reaches the caller with its code and the area hints, and
    HA-MCP reads no area registry of its own to check the same thing first."""
    entry = entity_registry.async_get_or_create("light", "demo", "test")

    with pytest.raises(ToolError) as exc_info:
        await EntityTools(core_client).ha_set_entity(
            entity_id=entry.entity_id, area_id="ghost_area"
        )

    body = error_body(exc_info)
    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert body["ha_error_code"] == "invalid_info"
    assert "ghost_area" in body["error"]["message"]
    assert any("area IDs" in s for s in body["error"]["suggestions"])
    assert "config/entity_registry/update" in sent_types(sent)
    assert "config/area_registry/list" not in sent_types(sent)
    stored = entity_registry.async_get(entry.entity_id)
    assert stored is not None and stored.area_id is None


# The sensor converts with the integration's device class (temperature), so
# a device class set in the registry or by the same call changes nothing.
@pytest.mark.parametrize(
    ("own", "call", "unit", "refused"),
    [
        (None, None, "°F", False),
        (None, None, None, False),
        (None, None, "kWh", True),
        ("energy", None, "kWh", True),
        (None, "energy", "kWh", True),
    ],
    ids=["listed", "cleared", "not-listed", "registry-class", "call-class"],
)
async def test_a_unit_core_does_not_list_for_the_device_class_is_refused(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    own: str | None,
    call: str | None,
    unit: str | None,
    refused: bool,
) -> None:
    """The units come from Core's list for the integration's device class."""
    assert await async_setup_component(hass, "sensor", {})
    entry = entity_registry.async_get_or_create(
        "sensor",
        "demo",
        "temp",
        original_device_class="temperature",
        unit_of_measurement="°C",
    )
    entity_registry.async_update_entity(entry.entity_id, device_class=own)
    options = {"sensor": {"unit_of_measurement": unit}}
    write = EntityTools(core_client).ha_set_entity(
        entity_id=entry.entity_id, options=options, device_class=call
    )

    if not refused:
        await write
        assert _options(entity_registry, entry.entity_id)["sensor"] == options["sensor"]
        return
    with pytest.raises(ToolError) as exc_info:
        await write

    body = error_body(exc_info)
    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert body["entity_id"] == entry.entity_id
    # The refusal names the units Core would take.
    assert "°F" in str(body["error"])
    assert "sensor" not in _options(entity_registry, entry.entity_id)


@pytest.mark.parametrize(
    ("device_class", "shown", "unit", "refused"),
    [
        ("temperature", "°C", "°F", False),
        ("temperature", None, "°F", False),
        ("temperature", "°C", None, False),
        ("temperature", "°C", "kWh", True),
        # Core converts from none of these, so it would store and ignore °F.
        ("temperature", "steps", "°F", True),
        (None, "°C", "°F", True),
        # Core also lists "no unit" for this class.
        ("power_factor", "%", "kWh", True),
    ],
    ids=[
        "listed",
        "no-state",
        "cleared",
        "not-listed",
        "other-unit",
        "no-class",
        "unitless-class",
    ],
)
async def test_a_number_takes_only_a_unit_core_converts_it_to(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    device_class: str | None,
    shown: str | None,
    unit: str | None,
    refused: bool,
) -> None:
    assert await async_setup_component(hass, "number", {})
    entity_id = entity_registry.async_get_or_create(
        "number", "demo", "target", original_device_class=device_class
    ).entity_id
    if shown is not None:
        hass.states.async_set(entity_id, "20", {"unit_of_measurement": shown})
    options = {"number": {"unit_of_measurement": unit}}
    write = EntityTools(core_client).ha_set_entity(entity_id=entity_id, options=options)

    if not refused:
        assert "warnings" not in await write
        assert _options(entity_registry, entity_id)["number"] == options["number"]
        return
    body = await rejected_call_body(write)

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert body["unit_of_measurement"] == unit
    assert "number" not in _options(entity_registry, entity_id)


@pytest.mark.parametrize(
    ("domain", "options", "refused"),
    [
        ("weather", {"temperature_unit": "°F", "wind_speed_unit": "Beaufort"}, None),
        ("weather", {"temperature_unit": None}, None),
        # Core lists no units for this key, so there is nothing to check.
        ("weather", {"custom": "value"}, None),
        ("weather", {"temperature_unit": "kWh"}, "temperature_unit"),
        (
            "weather",
            {"pressure_unit": "hPa", "visibility_unit": "°C"},
            "visibility_unit",
        ),
        ("light", {"temperature_unit": "°F"}, "temperature_unit"),
    ],
    ids=["listed", "cleared", "other-key", "not-listed", "one-of-two", "not-weather"],
)
async def test_a_weather_entity_takes_only_units_core_lists_for_the_option(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    domain: str,
    options: dict[str, Any],
    refused: str | None,
) -> None:
    assert await async_setup_component(hass, "weather", {})
    entity_id = entity_registry.async_get_or_create(domain, "demo", "home").entity_id
    write = EntityTools(core_client).ha_set_entity(
        entity_id=entity_id, options={"weather": options}
    )

    if refused is None:
        assert "warnings" not in await write
        assert _options(entity_registry, entity_id)["weather"] == options
        return
    body = await rejected_call_body(write)

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert body[refused] == options[refused]
    assert "weather" not in _options(entity_registry, entity_id)


@pytest.mark.parametrize(
    ("core_client", "domain", "values"),
    [
        ("component", "number", {"unit_of_measurement": "kWh"}),
        ("core", "number", {"unit_of_measurement": "kWh"}),
        ("component", "weather", {"temperature_unit": "kWh"}),
        ("core", "weather", {"temperature_unit": "kWh"}),
        # With the component, Core's own settings tool judges a sensor.
        ("core", "sensor", {"unit_of_measurement": "kWh"}),
    ],
    indirect=["core_client"],
)
async def test_a_unit_core_gave_no_list_for_is_written_with_a_warning(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    domain: str,
    values: dict[str, Any],
) -> None:
    """A unit that was never checked is not reported as a plain success."""
    # The domain is not set up, so Core does not know its units command.
    entry = entity_registry.async_get_or_create(
        domain, "demo", "temp", original_device_class="temperature"
    )
    options = {domain: values}

    result = await EntityTools(core_client).ha_set_entity(
        entity_id=entry.entity_id, options=options
    )

    assert any("not checked" in warning for warning in result["warnings"])
    assert _options(entity_registry, entry.entity_id)[domain] == values


@pytest.mark.parametrize(
    "options",
    [
        {"sensor": {"unit_of_measurement": "°F"}},
        {"number": {"unit_of_measurement": "°F"}},
        {"weather": {"temperature_unit": "°F"}},
    ],
    ids=["sensor", "number", "weather"],
)
async def test_options_for_an_unregistered_entity_say_it_is_not_registered(
    core_client: HomeAssistantClient, options: dict[str, Any]
) -> None:
    """The unit check has nothing to say about an entity Core does not know."""
    [domain] = options

    body = await rejected_call_body(
        EntityTools(core_client).ha_set_entity(
            entity_id=f"{domain}.not_there", options=options
        )
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"


async def test_a_write_that_sets_no_area_does_not_read_cores_version(
    core_client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> None:
    """Core's version decides only who checks an area, so a rename asks nothing."""
    entry = entity_registry.async_get_or_create("light", "demo", "test")

    with patch.object(
        core_client, "get_config", wraps=core_client.get_config
    ) as get_config:
        await EntityTools(core_client).ha_set_entity(
            entity_id=entry.entity_id, name="Renamed"
        )

    get_config.assert_not_awaited()
