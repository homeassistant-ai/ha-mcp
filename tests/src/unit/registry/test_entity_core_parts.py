"""What ha_get_entity and ha_get_device add from Core's own tools: an entity's
details and what uses an entity or a device."""

from typing import Any

import pytest
from homeassistant.config_entries import ConfigFlow
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_entities import EntityTools
from ha_mcp.tools.tools_registry import RegistryTools

from .._core_llm_tools import before_2027_1, since_2027_1
from .._llm_api_helpers import set_up_core_apis
from .._tool_errors import error_body, error_of
from ._entity_tools_core import registry_entity

LAMP = "light.kitchen"


@pytest.fixture
async def _core(hass: HomeAssistant, entity_registry: er.EntityRegistry) -> None:
    for domain in ("config", "search"):
        assert await async_setup_component(hass, domain, {})
    await set_up_core_apis(hass)
    registry_entity(entity_registry, LAMP)


@pytest.fixture
def tools(_core: None, component_core_client: HomeAssistantClient) -> EntityTools:
    return EntityTools(component_core_client)


async def _automations(hass: HomeAssistant, count: int, action: dict[str, Any]) -> None:
    """``count`` automations with ``action``: automation.uses_00 and so on."""
    config = [
        {
            "id": f"uses_{number:02}",
            "alias": f"Uses {number:02}",
            "triggers": [{"trigger": "event", "event_type": "test"}],
            "actions": [action],
        }
        for number in range(count)
    ]
    assert await async_setup_component(hass, "automation", {"automation": config})
    await hass.async_block_till_done()


def _turn_on(entity_id: str) -> dict[str, Any]:
    return {"action": "light.turn_on", "target": {"entity_id": entity_id}}


@pytest.fixture
async def unreachable(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> str:
    """An entity on a device of a made-up hub that does not answer, with a repair."""

    async def not_ready(core: HomeAssistant, entry: Any) -> bool:
        raise ConfigEntryNotReady("The hub does not answer")

    mock_integration(hass, MockModule("made_up", async_setup_entry=not_ready))
    mock_platform(hass, "made_up.config_flow", None)
    entry = MockConfigEntry(domain="made_up", title="Hub")
    entry.add_to_hass(hass)
    with mock_config_flow("made_up", ConfigFlow):
        await hass.config_entries.async_setup(entry.entry_id)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("made_up", "1")}, name="Lamp"
    )
    ir.async_create_issue(
        hass,
        "made_up",
        "old_firmware",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="old_firmware",
        config_entry_id=entry.entry_id,
    )
    return entity_registry.async_get_or_create(
        "light", "made_up", "1", config_entry=entry, device_id=device.id
    ).entity_id


@since_2027_1
async def test_details_say_why_an_entity_is_unavailable(
    tools: EntityTools, unreachable: str
) -> None:
    result = await tools.ha_get_entity(unreachable, include=["details"])

    details = result["details"]["result"]
    [integration] = details["integrations"]
    assert integration["reason"] == "The hub does not answer"
    assert details["device"]["name"] == "Lamp"
    assert [issue["issue_id"] for issue in details["issues"]] == ["old_firmware"]
    assert result["entity_entry"]["entity_id"] == unreachable


@since_2027_1
async def test_details_also_come_for_an_entity_without_a_registry_entry(
    hass: HomeAssistant, tools: EntityTools
) -> None:
    hass.states.async_set("sensor.yaml_only", "unavailable")

    result = await tools.ha_get_entity("sensor.yaml_only", include=["details"])

    assert result["entity_entry"] is None
    assert result["details"]["result"]["entity"]["state"] == "unavailable"


@since_2027_1
async def test_a_list_of_one_entity_gets_the_parts_too(
    hass: HomeAssistant, tools: EntityTools
) -> None:
    hass.states.async_set("sensor.yaml_only", "unavailable")

    result = await tools.ha_get_entity(["sensor.yaml_only"], include=["details"])

    assert result["details"]["result"]["entity"]["state"] == "unavailable"
    assert "warnings" not in result


@since_2027_1
async def test_the_parts_come_for_the_entity_a_unique_id_finds(
    tools: EntityTools,
) -> None:
    result = await tools.ha_get_entity(unique_id="kitchen", include=["details"])

    assert result["details"]["result"]["entity"]["entity_id"] == LAMP


@since_2027_1
async def test_the_automations_using_an_entity_come_in_pages(
    hass: HomeAssistant, tools: EntityTools
) -> None:
    await _automations(hass, 51, _turn_on(LAMP))

    first = await tools.ha_get_entity(LAMP, related_type="all")
    group = first["related_items"]["automation"]
    rest = await tools.ha_get_entity(
        LAMP, related_type="automation", related_offset=group["next_offset"]
    )

    assert group["results"]["automation.uses_00"] == "Uses 00"
    assert group["total"] == 51
    assert rest["related_items"]["automation"]["results"] == {
        "automation.uses_50": "Uses 50"
    }


@since_2027_1
async def test_what_still_uses_a_removed_entity_is_found(
    hass: HomeAssistant, tools: EntityTools
) -> None:
    await _automations(hass, 1, _turn_on("light.removed"))

    result = await tools.ha_get_entity("light.removed", related_type="automation")

    assert result["related_items"]["automation"]["results"] == {
        "automation.uses_00": "Uses 00"
    }


@since_2027_1
@pytest.mark.parametrize("unknown", ["dashboard", ""], ids=["dashboard", "blank"])
async def test_a_type_core_does_not_know_keeps_the_entry(
    tools: EntityTools, unknown: str
) -> None:
    result = await tools.ha_get_entity(LAMP, related_type=unknown)

    [warning] = result["warnings"]
    assert warning.startswith("related_items unavailable: ")
    assert "related_items" not in result
    assert result["entity_entry"]["entity_id"] == LAMP


@since_2027_1
async def test_a_device_names_the_automations_that_use_it(
    hass: HomeAssistant,
    _core: None,
    component_core_client: HomeAssistantClient,
    device_registry: dr.DeviceRegistry,
) -> None:
    entry = MockConfigEntry(domain="demo")
    entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("demo", "1")}
    )
    await _automations(
        hass, 1, {"action": "light.turn_on", "target": {"device_id": device.id}}
    )

    result = await RegistryTools(component_core_client).ha_get_device(
        device_id=device.id, related_type="automation"
    )

    assert result["related_items"]["automation"]["results"] == {
        "automation.uses_00": "Uses 00"
    }
    assert result["device"]["related"]["automation"] == ["automation.uses_00"]


@before_2027_1
async def test_an_older_core_answers_the_entry_and_names_the_version_it_needs(
    tools: EntityTools,
) -> None:
    result = await tools.ha_get_entity(LAMP, include=["details"], related_type="all")

    assert result["entity_entry"]["entity_id"] == LAMP
    needs = "needs Home Assistant 2027.1 or newer"
    assert result["warnings"] == [
        f"details unavailable: config__get_entity_details {needs}",
        f"related_items unavailable: search__get_related {needs}",
    ]


@before_2027_1
async def test_an_older_core_says_why_it_cannot_tell_what_uses_a_removed_entity(
    tools: EntityTools,
) -> None:
    """The bare not-found read as "nothing uses it"."""
    with pytest.raises(ToolError) as exc:
        await tools.ha_get_entity("light.removed", related_type="automation")

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"
    assert "needs Home Assistant 2027.1" in str(exc.value)


async def test_an_offset_without_its_type_is_not_ignored_silently(
    tools: EntityTools, component_core_client: HomeAssistantClient
) -> None:
    entity = await tools.ha_get_entity(LAMP, related_offset=50)
    devices = await RegistryTools(component_core_client).ha_get_device(
        related_offset=50
    )

    for result in (entity, devices):
        assert "related_offset ignored" in result["warnings"][0]


async def test_without_the_component_the_entry_comes_with_the_install_advice(
    _core: None, core_client: HomeAssistantClient
) -> None:
    result = await EntityTools(core_client).ha_get_entity(LAMP, include=["details"])

    assert result["entity_entry"]["entity_id"] == LAMP
    assert "details" not in result
    assert "details could not be read" in result["warnings"][-1]


async def test_an_entity_core_does_not_know_at_all_stays_not_found(
    tools: EntityTools,
) -> None:
    with pytest.raises(ToolError) as exc:
        await tools.ha_get_entity(
            "light.nowhere", include=["details"], related_type="all"
        )

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"


async def test_an_entity_not_found_with_nothing_to_ask_core_keeps_its_error(
    tools: EntityTools,
) -> None:
    with pytest.raises(ToolError) as exc:
        await tools.ha_get_entity("light.nowhere", related_offset=50)

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"
    assert "warnings" not in error_body(exc)


async def test_a_list_of_entities_says_the_parts_were_left_out(
    hass: HomeAssistant, tools: EntityTools
) -> None:
    """Also when only one of them has a registry entry, and for no entity."""
    hass.states.async_set("sensor.yaml_only", "on")

    result = await tools.ha_get_entity([LAMP, "sensor.yaml_only"], include=["details"])
    registry_wide = await tools.ha_get_entity(include=["details"])

    assert "details" not in result
    assert result["warnings"] == ["include ignored: for one entity only"]
    assert "include ignored: for one entity only" in registry_wide["warnings"]


async def test_a_device_list_says_related_type_was_left_out(
    _core: None, component_core_client: HomeAssistantClient
) -> None:
    result = await RegistryTools(component_core_client).ha_get_device(
        related_type="all"
    )

    assert "one device" in result["warnings"][0]
