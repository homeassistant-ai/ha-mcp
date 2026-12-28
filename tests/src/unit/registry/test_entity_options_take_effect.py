"""An option of each domain, written with ha_set_entity on a real ``hass``.

``config/entity_registry/update`` stores whatever it is sent, so a stored option
proves nothing: the entity has to act on it, or the reply has to say so.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from homeassistant.components.alarm_control_panel import AlarmControlPanelEntity
from homeassistant.components.alarm_control_panel.const import CodeFormat
from homeassistant.components.device_tracker import BaseScannerEntity, SourceType
from homeassistant.components.lock import LockEntity
from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.vacuum import StateVacuumEntity, VacuumEntityFeature
from homeassistant.components.weather import WeatherEntity
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import setup_test_component_platform

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_entities import EntityTools

from .._core_setup import add_test_entry
from ._entity_tools_core import stored_entry

# What the devices below were told to do.
received: list[Any] = []


class _Alarm(AlarmControlPanelEntity):
    _attr_unique_id = "one"
    _attr_code_format = CodeFormat.NUMBER

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        received.append(code)


class _Phone(BaseScannerEntity):
    _attr_unique_id = "one"
    _attr_entity_registry_enabled_default = True
    _attr_source_type = SourceType.ROUTER

    @property
    def is_connected(self) -> bool:
        return True


class _Lock(LockEntity):
    _attr_unique_id = "one"
    _attr_code_format: str | None = "^[0-9]{4}$"

    async def async_unlock(self, **kwargs: Any) -> None:
        received.append(kwargs.get("code"))


class _LockWithoutCode(_Lock):
    _attr_code_format = None


class _Number(NumberEntity):
    _attr_unique_id = "one"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = "°C"
    _attr_native_value = 20


class _Sensor(SensorEntity):
    _attr_unique_id = "one"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = "°C"
    _attr_native_value = 20


class _Vacuum(StateVacuumEntity):
    _attr_unique_id = "one"
    _attr_supported_features = VacuumEntityFeature.CLEAN_AREA

    async def async_clean_segments(self, segment_ids: list[str], **_: Any) -> None:
        received.extend(segment_ids)


class _Weather(WeatherEntity):
    _attr_unique_id = "one"
    _attr_native_temperature_unit = "°C"
    _attr_native_temperature = 20


@dataclass
class _Case:
    entity: type[Entity]
    option: dict[str, Any]
    # The option's effect: an attribute (or the state itself), or what the
    # device received from an action that names no value of its own.
    state: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    action: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    received: list[Any] = field(default_factory=list)

    def shown(self, state: State | None) -> bool:
        assert state is not None
        return self.state in (None, state.state) and all(
            state.attributes.get(key) == value for key, value in self.attributes.items()
        )


CASES = {
    "alarm_control_panel": _Case(
        _Alarm, {"default_code": "1234"}, action="alarm_disarm", received=["1234"]
    ),
    "device_tracker": _Case(_Phone, {"associated_zone": "zone.office"}, state="Office"),
    "lock": _Case(_Lock, {"default_code": "1234"}, action="unlock", received=["1234"]),
    "number": _Case(_Number, {"unit_of_measurement": "°F"}, state="68.0"),
    "sensor": _Case(
        _Sensor,
        {"unit_of_measurement": "°F"},
        state="68.0",
        attributes={"unit_of_measurement": "°F"},
    ),
    "vacuum": _Case(
        _Vacuum,
        {"area_mapping": {"hall": ["s1"]}},
        action="clean_area",
        data={"cleaning_area_id": ["hall"]},
        received=["s1"],
    ),
    "weather": _Case(
        _Weather,
        {"temperature_unit": "°F", "wind_speed_unit": "mph"},
        attributes={"temperature": 68, "wind_speed_unit": "mph"},
    ),
}


async def _add(
    hass: HomeAssistant, domain: str, entity_class: type[Entity] | None = None
) -> str:
    """The case's entity, on a platform of a made-up integration."""
    received.clear()
    # Core's sensor settings tool belongs to its LLM API.
    assert await async_setup_component(hass, "llm", {})
    # The entity settings page asks the frontend integration for its icons.
    assert await async_setup_component(hass, "frontend", {})
    assert await async_setup_component(
        hass, "zone", {"zone": {"name": "Office", "latitude": 1, "longitude": 2}}
    )
    entity = (entity_class or CASES[domain].entity)()
    setup_test_component_platform(hass, domain, [entity], from_config_entry=True)
    assert await async_setup_component(hass, domain, {})
    component = hass.data[DATA_INSTANCES][domain]
    assert await component.async_setup_entry(add_test_entry(hass))
    await hass.async_block_till_done()
    return str(entity.entity_id)


@pytest.fixture
def tools(
    core_registries: None, component_core_client: HomeAssistantClient
) -> EntityTools:
    return EntityTools(component_core_client)


@pytest.mark.parametrize("domain", CASES)
async def test_an_option_the_tool_writes_changes_what_the_entity_does(
    hass: HomeAssistant, tools: EntityTools, domain: str
) -> None:
    case = CASES[domain]
    entity_id = await _add(hass, domain)
    if not case.action:
        assert not case.shown(hass.states.get(entity_id))

    await tools.ha_set_entity(entity_id=entity_id, options={domain: case.option})
    await hass.async_block_till_done()

    if case.action:
        await hass.services.async_call(
            domain, case.action, {"entity_id": entity_id, **case.data}, blocking=True
        )
    assert case.shown(hass.states.get(entity_id))
    assert received == case.received


async def test_what_the_lock_says_against_a_code_is_a_warning(
    hass: HomeAssistant, tools: EntityTools
) -> None:
    """Core stored it and answered success; the lock then refused to unlock."""
    entity_id = await _add(hass, "lock")

    result = await tools.ha_set_entity(
        entity_id=entity_id, options={"lock": {"default_code": "12"}}
    )

    [warning] = result["warnings"]
    assert "^[0-9]{4}$" in warning


async def test_an_alarm_panels_code_given_as_a_number_is_stored_as_text(
    hass: HomeAssistant, tools: EntityTools, entity_registry: er.EntityRegistry
) -> None:
    entity_id = await _add(hass, "alarm_control_panel")

    await tools.ha_set_entity(
        entity_id=entity_id, options={"alarm_control_panel": {"default_code": 1234}}
    )

    assert stored_entry(entity_registry, entity_id).options["alarm_control_panel"] == {
        "default_code": "1234"
    }


async def test_clearing_a_locks_code_is_not_judged_by_the_lock(
    hass: HomeAssistant, tools: EntityTools
) -> None:
    """The lock checks a call without a code against its stored one, which says
    nothing of an empty setting: the entity's dialog stores that unremarked."""
    entity_id = await _add(hass, "lock")

    result = await tools.ha_set_entity(
        entity_id=entity_id, options={"lock": {"default_code": ""}}
    )

    assert "warnings" not in result


@pytest.mark.parametrize("code", ["1234", 1234])
async def test_a_code_the_lock_takes_needs_no_note(
    hass: HomeAssistant,
    tools: EntityTools,
    entity_registry: er.EntityRegistry,
    code: str | int,
) -> None:
    """Core stores a number as given, and every use of the lock then failed."""
    entity_id = await _add(hass, "lock")

    result = await tools.ha_set_entity(
        entity_id=entity_id, options={"lock": {"default_code": code}}
    )

    assert stored_entry(entity_registry, entity_id).options["lock"] == {
        "default_code": "1234"
    }
    assert not {"warnings", "options_not_checked"} & result.keys()


async def test_a_code_of_a_lock_that_takes_none_is_named_as_not_checked(
    hass: HomeAssistant, tools: EntityTools
) -> None:
    entity_id = await _add(hass, "lock", _LockWithoutCode)

    result = await tools.ha_set_entity(
        entity_id=entity_id, options={"lock": {"default_code": "12"}}
    )

    assert result["options_not_checked"] == {"lock": ["default_code"]}


async def test_no_options_take_a_domains_options_off_the_entity(
    hass: HomeAssistant, tools: EntityTools, entity_registry: er.EntityRegistry
) -> None:
    entity_id = await _add(hass, "number")
    await tools.ha_set_entity(
        entity_id=entity_id, options={"number": {"unit_of_measurement": "°F"}}
    )

    await tools.ha_set_entity(entity_id=entity_id, options={"number": {}})
    await hass.async_block_till_done()

    assert not stored_entry(entity_registry, entity_id).options["number"]
    state = hass.states.get(entity_id)
    assert state is not None and state.state == "20"
