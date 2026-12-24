"""ha_set_entity leaves every check to Core: Core 2026.12's refusal of an
unknown area reaches the caller, and an option Core stores without a check is
judged by what the entity shows after the write. Everything runs on a real
``hass``.
"""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.weather import WeatherEntity
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import setup_test_component_platform

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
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


class _Number(NumberEntity):
    _attr_unique_id = "target"
    _attr_name = "Target"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_value = 20


class _Sensor(SensorEntity):
    _attr_unique_id = "target"
    _attr_name = "Target"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_value = 20


class _Weather(WeatherEntity):
    _attr_unique_id = "target"
    _attr_name = "Target"
    _attr_condition = "sunny"
    _attr_native_temperature = 20
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS


@pytest.fixture
async def targets(hass: HomeAssistant) -> None:
    """``number.target``, ``sensor.target`` and ``weather.target``, in °C."""
    for domain, entity in (
        ("number", _Number()),
        ("sensor", _Sensor()),
        ("weather", _Weather()),
    ):
        setup_test_component_platform(hass, domain, [entity])
        assert await async_setup_component(hass, domain, {domain: {"platform": "test"}})
    await hass.async_block_till_done()


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize(
    ("domain", "options", "shown"),
    [
        ("number", {"unit_of_measurement": "kWh"}, {"unit_of_measurement": "°C"}),
        (
            "weather",
            {"temperature_unit": "kWh", "wind_speed_unit": "Beaufort"},
            {"temperature_unit": "°C"},
        ),
    ],
)
async def test_a_unit_the_entity_does_not_use_is_named_with_the_one_it_shows(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    domain: str,
    options: dict[str, Any],
    shown: dict[str, Any],
) -> None:
    """Core stores the unit and answers success while the entity keeps its own."""
    result = await EntityTools(core_client).ha_set_entity(
        entity_id=f"{domain}.target", options={domain: options}
    )

    assert result["options_not_applied"] == {domain: shown}
    assert _options(entity_registry, f"{domain}.target")[domain] == options


@pytest.mark.usefixtures("targets")
async def test_a_sensors_unused_unit_is_stored_with_cores_objection_beside_it(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    request: pytest.FixtureRequest,
) -> None:
    """Core's update takes the unit; the component adds what the check of Core's
    own settings tool says against it."""
    options = {"unit_of_measurement": "kWh"}

    result = await EntityTools(core_client).ha_set_entity(
        entity_id="sensor.target", options={"sensor": options}
    )

    assert result["options_not_applied"] == {"sensor": {"unit_of_measurement": "°C"}}
    # Core adds a sensor's suggested precision beside it.
    stored = _options(entity_registry, "sensor.target")["sensor"]
    assert options.items() <= stored.items()
    assert result["entity_entry"]["options"]["sensor"] == options
    hints = result.get("warnings", [])
    assert ["Allowed units: " in hint for hint in hints] == (
        [True] if "[component]" in request.node.name else []
    )


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize(
    ("domain", "options"),
    [
        ("number", {"unit_of_measurement": "°F"}),
        ("number", {"unit_of_measurement": None}),
        ("sensor", {"unit_of_measurement": "°F"}),
        ("weather", {"temperature_unit": "°F"}),
    ],
)
async def test_an_option_the_entity_uses_is_a_plain_success(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    domain: str,
    options: dict[str, Any],
) -> None:
    result = await EntityTools(core_client).ha_set_entity(
        entity_id=f"{domain}.target", options={domain: options}
    )

    assert not {"options_not_applied", "options_not_checked", "warnings"} & set(result)
    # Core adds a sensor's suggested precision beside them.
    stored = _options(entity_registry, f"{domain}.target")[domain]
    assert {key: stored[key] for key in options} == options


@pytest.mark.usefixtures("targets")
async def test_stored_options_are_no_failure_when_the_state_cannot_be_read(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        core_client,
        "get_entity_state",
        AsyncMock(side_effect=HomeAssistantConnectionError("closed")),
    )
    options = {"number": {"unit_of_measurement": "°F"}}

    result = await EntityTools(core_client).ha_set_entity(
        entity_id="number.target", options=options
    )

    assert result["success"] is True
    assert "closed" in result["warnings"][0]
    assert _options(entity_registry, "number.target")["number"] == options["number"]


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize(
    ("core_client", "unconfirmed"),
    [("component", ["precision"]), ("core", ["display_precision", "precision"])],
    indirect=["core_client"],
)
async def test_a_sensor_option_core_does_not_check_is_named(
    core_client: HomeAssistantClient, unconfirmed: list[str]
) -> None:
    """Core's own check, which the component runs, covers ``display_precision``
    and says nothing of a misspelled key, which Core stores all the same."""
    result = await EntityTools(core_client).ha_set_entity(
        entity_id="sensor.target",
        options={"sensor": {"display_precision": 1, "precision": 2}},
    )

    assert result["options_not_checked"] == {"sensor": unconfirmed}


class _Unitless(NumberEntity):
    _attr_unique_id = "unitless"
    _attr_name = "Unitless"
    _attr_native_value = 20


@pytest.mark.parametrize(
    "options",
    [
        {"number": {"unit_of_measurement": "°F"}},
        {"weather": {"temperature_unit": "°F"}},
    ],
    ids=["unitless", "another-domain"],
)
async def test_an_option_the_state_does_not_show_is_named_as_not_checked(
    hass: HomeAssistant, core_client: HomeAssistantClient, options: dict[str, Any]
) -> None:
    """Core stores both, and nothing in the state says they have no effect."""
    setup_test_component_platform(hass, "number", [_Unitless()])
    assert await async_setup_component(hass, "number", {"number": {"platform": "test"}})
    await hass.async_block_till_done()

    result = await EntityTools(core_client).ha_set_entity(
        entity_id="number.unitless", options=options
    )

    assert result["options_not_checked"] == {d: list(v) for d, v in options.items()}
    assert "options_not_applied" not in result


async def test_a_unit_for_an_entity_not_loaded_is_not_called_unused(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    hass: HomeAssistant,
) -> None:
    """Core restores its state with the unit from before the write."""
    entry = entity_registry.async_get_or_create(
        "number", "test", "restored", unit_of_measurement="°C"
    )
    entry.write_unavailable_state(hass)

    result = await EntityTools(core_client).ha_set_entity(
        entity_id=entry.entity_id, options={"number": {"unit_of_measurement": "°F"}}
    )

    assert "options_not_applied" not in result
    assert result["options_not_checked"] == {"number": ["unit_of_measurement"]}


@pytest.mark.usefixtures("targets")
async def test_options_set_with_a_rename_are_read_back_under_the_new_id(
    core_client: HomeAssistantClient,
) -> None:
    result = await EntityTools(core_client).ha_set_entity(
        entity_id="number.target",
        new_entity_id="number.renamed",
        options={"number": {"unit_of_measurement": "kWh"}},
    )

    assert result["options_not_applied"] == {"number": {"unit_of_measurement": "°C"}}


@pytest.mark.usefixtures("targets")
async def test_a_disabled_entitys_options_get_a_warning(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
) -> None:
    """It has no state, so nothing shows whether it can use the unit."""
    entity_registry.async_update_entity(
        "number.target", disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    options = {"number": {"unit_of_measurement": "kWh"}}

    result = await EntityTools(core_client).ha_set_entity(
        entity_id="number.target", options=options
    )

    assert "Entity not found" in result["warnings"][0]
    assert "options_not_applied" not in result
    assert _options(entity_registry, "number.target")["number"] == options["number"]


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
    """Core refuses options for an entity it does not know."""
    [domain] = options

    body = await rejected_call_body(
        EntityTools(core_client).ha_set_entity(
            entity_id=f"{domain}.not_there", options=options
        )
    )

    assert body["error"]["code"] == "ENTITY_NOT_FOUND"
    assert "ha_search" in body["error"]["suggestion"]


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
