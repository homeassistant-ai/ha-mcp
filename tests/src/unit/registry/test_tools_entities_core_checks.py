"""ha_set_entity leaves every check to Core and the UI: Core 2026.12's refusal
of an unknown area reaches the caller; with the component Core's own settings
tool writes a sensor's options and the installed frontend's entity settings judge
the others; an option nothing judges is read back from what the entity shows.
Everything runs on a real ``hass``.
"""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.weather import WeatherEntity
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, setup_test_component_platform

from custom_components.ha_mcp_tools.frontend_build import FrontendBuild
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.tools.tools_entities import EntityTools

from .._command_faults import remove_commands, unanswered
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


@pytest.fixture(autouse=True)
async def frontend_integration(hass: HomeAssistant) -> None:
    """The frontend integration every installation has: the entity settings
    editor asks it for its icons."""
    assert await async_setup_component(hass, "frontend", {})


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
@pytest.mark.parametrize("core_client", ["core"], indirect=True)
@pytest.mark.parametrize(
    ("domain", "options", "shown"),
    [
        ("number", {"unit_of_measurement": "kWh"}, {"unit_of_measurement": "°C"}),
        ("sensor", {"unit_of_measurement": "kWh"}, {"unit_of_measurement": "°C"}),
        (
            "weather",
            {"temperature_unit": "kWh", "wind_speed_unit": "Beaufort"},
            {"temperature_unit": "°C"},
        ),
    ],
)
async def test_without_the_component_a_unit_not_used_is_named_with_the_one_shown(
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
    stored = _options(entity_registry, f"{domain}.target")[domain]
    assert options.items() <= stored.items()


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
@pytest.mark.parametrize(
    ("domain", "options", "offered"),
    [
        # Core's own settings tool refuses these two.
        ("sensor", {"unit_of_measurement": "kWh"}, "Allowed units: K, °C, °F"),
        ("sensor", {"precision": 2}, "not a valid option at 'precision'"),
        # The UI's entity settings offer no such choice for these.
        ("number", {"unit_of_measurement": "kWh"}, "offer: K, °C, °F"),
        ("weather", {"temperature_unit": "kWh"}, "offer: °C, °F"),
        ("weather", {"wind_unit": "mph"}, "have no 'wind_unit'"),
    ],
)
@pytest.mark.parametrize("placed", ["alone", "device", "device-area", "own-area"])
async def test_what_the_ui_does_not_offer_is_refused_unwritten(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    domain: str,
    options: dict[str, Any],
    offered: str,
    placed: str,
) -> None:
    """The UI's editor also reads the entity's device and area."""
    kitchen = ar.async_get(hass).async_create("Kitchen").id
    if placed != "alone":
        entry = MockConfigEntry(domain="test")
        entry.add_to_hass(hass)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("test", "d")}, name="Box"
        )
        if placed == "device-area":
            dr.async_get(hass).async_update_device(device.id, area_id=kitchen)
        entity_registry.async_update_entity(
            f"{domain}.target",
            device_id=device.id,
            area_id=kitchen if placed == "own-area" else None,
        )
    before = _options(entity_registry, f"{domain}.target")

    body = await rejected_call_body(
        EntityTools(core_client).ha_set_entity(
            entity_id=f"{domain}.target", name="Renamed", options={domain: options}
        )
    )

    assert body["error"]["code"] == (
        "VALIDATION_FAILED" if domain == "sensor" else "VALIDATION_INVALID_PARAMETER"
    )
    assert offered in body["error"]["message"]
    stored = entity_registry.async_get(f"{domain}.target")
    assert stored is not None and stored.name is None
    assert _options(entity_registry, f"{domain}.target") == before


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_cores_tool_keeps_the_sensor_options_not_sent(
    core_client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> None:
    tools = EntityTools(core_client)
    for options in ({"unit_of_measurement": "°F"}, {"display_precision": 1}):
        result = await tools.ha_set_entity(
            entity_id="sensor.target", options={"sensor": options}
        )

    stored = _options(entity_registry, "sensor.target")["sensor"]
    assert stored["unit_of_measurement"] == "°F"
    assert stored["display_precision"] == 1
    assert result["entity_entry"]["options"]["sensor"] == stored
    assert not {"options_not_applied", "options_not_checked", "warnings"} & set(result)


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_stored_sensor_options_may_be_sent_back_and_the_entry_is_not_read_again(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    sent: AsyncMock,
) -> None:
    """Core's tool does not take the precision Core itself suggests."""
    entity_registry.async_update_entity_options(
        "sensor.target", "sensor", {"suggested_display_precision": 1}
    )
    options = {"suggested_display_precision": 1, "display_precision": 3}

    result = await EntityTools(core_client).ha_set_entity(
        entity_id="sensor.target", options={"sensor": options}
    )

    assert _options(entity_registry, "sensor.target")["sensor"] == options
    assert result["entity_entry"]["options"]["sensor"] == options
    assert "config/entity_registry/get" not in sent_types(sent)


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_null_clears_a_sensor_option_and_one_cores_tool_does_not_know(
    core_client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> None:
    entity_registry.async_update_entity_options(
        "sensor.target", "sensor", {"precision": 2, "display_precision": 1, "kept": 3}
    )

    result = await EntityTools(core_client).ha_set_entity(
        entity_id="sensor.target",
        options={"sensor": {"precision": None, "display_precision": None}},
    )

    # Core adds the precision it suggests.
    stored = _options(entity_registry, "sensor.target")["sensor"]
    assert set(stored) - {"suggested_display_precision"} == {"kept"}
    assert not {"precision", "display_precision"} & set(
        result["entity_entry"]["options"]["sensor"]
    )


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
@pytest.mark.parametrize(
    ("fault", "named"),
    [
        ("no-editor", "entity-registry-settings-editor.ts"),
        ("no-units", "device_class_convertible_units"),
    ],
    ids=["no-editor", "no-units"],
)
async def test_a_check_the_ui_could_not_make_writes_nothing(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    named: str,
) -> None:
    """A frontend whose editor does not open, and Core not answering its units."""
    if fault == "no-editor":
        monkeypatch.setattr(FrontendBuild, "module_at", lambda _build, _source: None)
    else:
        remove_commands(hass, "number/device_class_convertible_units")
    before = entity_registry.async_get("number.target")

    body = await rejected_call_body(
        EntityTools(core_client).ha_set_entity(
            entity_id="number.target",
            name="Renamed",
            options={"number": {"unit_of_measurement": "°F"}},
        )
    )

    assert named in body["error"]["message"]
    assert entity_registry.async_get("number.target") == before


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_an_update_lost_after_the_sensor_options_names_them_as_saved(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = {"sensor": {"display_precision": 1}}
    async with unanswered(hass, "config/entity_registry/update", monkeypatch):
        body = await rejected_call_body(
            EntityTools(core_client).ha_set_entity(
                entity_id="sensor.target", name="Renamed", options=options
            )
        )

    assert body["write_outcome_unknown"] is True
    assert body["options_succeeded"] == options


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_sensor_options_and_a_new_entity_id_are_set_in_one_call(
    core_client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> None:
    result = await EntityTools(core_client).ha_set_entity(
        entity_id="sensor.target",
        new_entity_id="sensor.renamed",
        options={"sensor": {"display_precision": 1}},
    )

    assert result["entity_id"] == "sensor.renamed"
    assert (
        _options(entity_registry, "sensor.renamed")["sensor"]["display_precision"] == 1
    )


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_an_unknown_label_is_refused_before_the_sensor_options_are_saved(
    core_client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> None:
    before = entity_registry.async_get("sensor.target")

    await rejected_call_body(
        EntityTools(core_client).ha_set_entity(
            entity_id="sensor.target",
            labels=["no_such_label"],
            options={"sensor": {"display_precision": 1}},
        )
    )

    assert entity_registry.async_get("sensor.target") == before


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_sensor_options_sent_without_an_answer_may_have_been_saved(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with unanswered(hass, "ha_mcp_tools/sensor_options", monkeypatch):
        body = await rejected_call_body(
            EntityTools(core_client).ha_set_entity(
                entity_id="sensor.target", options={"sensor": {"display_precision": 1}}
            )
        )

    assert body["write_outcome_unknown"] is True
    assert (body["entity_id"], body["options_domain"]) == ("sensor.target", "sensor")


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
@pytest.mark.parametrize(
    "other",
    [{"name": "Renamed"}, {"new_entity_id": "sensor.other"}, {"disabled_by": "user"}],
    ids=["name", "entity-id", "disabled"],
)
async def test_another_setting_among_the_sensor_options_changes_nothing(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    other: dict[str, Any],
) -> None:
    """Core's tool takes the entry's other settings too."""
    before = entity_registry.async_get("sensor.target")

    body = await rejected_call_body(
        EntityTools(core_client).ha_set_entity(
            entity_id="sensor.target",
            options={"sensor": {"display_precision": 1, **other}},
        )
    )

    [key] = other
    assert body["error"]["code"] == "VALIDATION_FAILED"
    assert f"'{key}'" in body["error"]["message"]
    assert entity_registry.async_get("sensor.target") == before


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_another_domains_options_not_sent_are_kept_and_null_clears_one(
    core_client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> None:
    """Core's update replaces them; the UI sends the stored ones back."""
    tools = EntityTools(core_client)

    async def stored_after(options: dict[str, Any]) -> Any:
        await tools.ha_set_entity(
            entity_id="weather.target", options={"weather": options}
        )
        return _options(entity_registry, "weather.target").get("weather")

    await stored_after({"temperature_unit": "°F"})
    both = {"temperature_unit": "°F", "wind_speed_unit": "mph"}
    assert await stored_after({"wind_speed_unit": "mph"}) == both
    assert await stored_after({"temperature_unit": None}) == {"wind_speed_unit": "mph"}
    assert not await stored_after({})


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["component"], indirect=True)
async def test_a_refused_update_names_the_sensor_options_already_saved(
    core_client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> None:
    options = {"sensor": {"display_precision": 1}}

    body = await rejected_call_body(
        EntityTools(core_client).ha_set_entity(
            entity_id="sensor.target", area_id="ghost_area", options=options
        )
    )

    assert body["ha_error_code"] == "invalid_info"
    assert body["partial"] is True
    assert body["options_succeeded"] == options
    assert (
        _options(entity_registry, "sensor.target")["sensor"]["display_precision"] == 1
    )


@pytest.mark.parametrize("core_client", ["component"], indirect=True)
@pytest.mark.parametrize(
    "domain",
    ["alarm_control_panel", "calendar", "camera", "cover", "device_tracker"]
    + ["light", "lock", "switch", "vacuum"],
)
async def test_an_option_the_editor_shows_no_choices_for_is_written(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    domain: str,
) -> None:
    """The UI sets these elsewhere or as free text."""
    entry = entity_registry.async_get_or_create(domain, "test", "target")
    hass.states.async_set(entry.entity_id, "on")

    result = await EntityTools(core_client).ha_set_entity(
        entity_id=entry.entity_id, options={domain: {"default_code": "1234"}}
    )

    assert result["options_not_checked"] == {domain: ["default_code"]}
    assert _options(entity_registry, entry.entity_id)[domain] == {
        "default_code": "1234"
    }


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
    # Core adds a sensor's suggested precision beside them; null clears one.
    stored = _options(entity_registry, f"{domain}.target").get(domain, {})
    assert {key: stored.get(key) for key in options} == options


@pytest.mark.usefixtures("targets")
@pytest.mark.parametrize("core_client", ["core"], indirect=True)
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
@pytest.mark.parametrize("core_client", ["core"], indirect=True)
async def test_without_the_component_a_sensor_option_not_shown_is_named(
    core_client: HomeAssistantClient,
) -> None:
    result = await EntityTools(core_client).ha_set_entity(
        entity_id="sensor.target",
        options={"sensor": {"display_precision": 1, "precision": 2}},
    )

    assert result["options_not_checked"] == {
        "sensor": ["display_precision", "precision"]
    }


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
@pytest.mark.parametrize("core_client", ["core"], indirect=True)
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
