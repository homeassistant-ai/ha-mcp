"""ha_call_service takes Home Assistant's target block through Core (#2632).

Core validates and expands the target through its own ``extract_from_target``
and runs the call through ``homeassistant__call_action``. The devices below are
Core light and cover entities, so the calls, expansions, skips and states are
all Core's own.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.errors import ErrorCode
from ha_mcp.tools import tools_service
from ha_mcp.tools.tools_service import ServiceTools

from ._core_setup import add_test_entry
from ._llm_api_helpers import set_up_core_apis
from ._switched_states import set_up_devices
from ._tool_errors import rejected_call_body


@pytest.fixture
def tools(component_core_client: HomeAssistantClient) -> ServiceTools:
    return ServiceTools(component_core_client, None)


@pytest.fixture(autouse=True)
async def core_apis(hass: HomeAssistant) -> None:
    await set_up_core_apis(hass)


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    return add_test_entry(hass)


async def rejection(tools: ServiceTools, **kwargs: Any) -> dict[str, Any]:
    return await rejected_call_body(tools.ha_call_service(**kwargs))


def _link_entity(
    hass: HomeAssistant,
    entity_id: str,
    *,
    area_id: str | None = None,
    device_id: str | None = None,
    labels: set[str] | None = None,
) -> None:
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    assert entry is not None, f"{entity_id} has no registry entry"
    if area_id:
        registry.async_update_entity(entity_id, area_id=area_id)
    if device_id:
        registry.async_update_entity(entity_id, device_id=device_id)
    if labels:
        registry.async_update_entity(entity_id, labels=labels)


def _state(hass: HomeAssistant, entity_id: str) -> State:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state


@pytest.fixture
async def scoped(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    floor_registry: fr.FloorRegistry,
    label_registry: lr.LabelRegistry,
) -> dict[str, str]:
    """One real light reachable through each of the four scope members."""
    await set_up_devices(hass, {"light.kitchen": "on"})
    floor = floor_registry.async_create("Ground")
    area = area_registry.async_create("Kitchen", floor_id=floor.floor_id)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "kitchen")},
    )
    device_registry.async_update_device(device.id, area_id=area.id)
    label = label_registry.async_create("Night")
    _link_entity(
        hass,
        "light.kitchen",
        device_id=device.id,
        labels={label.label_id},
    )
    return {
        "entity_id": "light.kitchen",
        "device_id": device.id,
        "area_id": area.id,
        "floor_id": floor.floor_id,
        "label_id": label.label_id,
    }


@pytest.mark.usefixtures("config_entry")
async def test_target_entity_id_reaches_core_and_returns_context(
    tools: ServiceTools, hass: HomeAssistant
) -> None:
    devices = await set_up_devices(hass, {"light.kitchen": "on"})

    result = await tools.ha_call_service(
        "light", "turn_off", target={"entity_id": "light.kitchen"}
    )

    assert result["success"] is True
    assert result["entity_id"] == "light.kitchen"
    assert result["target"] == {"entity_id": "light.kitchen"}
    assert result["context_id"]
    assert result["context"] == {"id": result["context_id"]}
    assert [record["entity_id"] for record in result["result"]] == ["light.kitchen"]
    assert result["result"][0]["state"] == "off"
    assert devices.targets() == ["light.kitchen"]
    assert _state(hass, "light.kitchen").state == "off"


@pytest.mark.usefixtures("config_entry")
async def test_entity_id_parameter_wins_over_target_and_warns(
    tools: ServiceTools, hass: HomeAssistant
) -> None:
    devices = await set_up_devices(hass, {"light.kitchen": "on", "light.hall": "on"})

    result = await tools.ha_call_service(
        "light",
        "turn_off",
        entity_id="light.kitchen",
        target={"entity_id": "light.hall"},
    )

    assert devices.targets() == ["light.kitchen"]
    assert _state(hass, "light.hall").state == "on"
    assert any(
        "replaced target.entity_id" in item for item in result.get("warnings", [])
    )


@pytest.mark.usefixtures("config_entry")
async def test_target_and_data_together_reach_core(
    tools: ServiceTools, hass: HomeAssistant
) -> None:
    devices = await set_up_devices(hass, {"light.kitchen": "on"})

    result = await tools.ha_call_service(
        "light",
        "turn_on",
        target={"entity_id": "light.kitchen"},
        data={"brightness": 120},
    )

    assert result["parameters"] == {"brightness": 120}
    assert devices.calls[0].entity_id == "light.kitchen"
    assert devices.calls[0].data == {"brightness": 120}


@pytest.mark.usefixtures("config_entry")
async def test_data_target_entity_is_sent_as_target(
    tools: ServiceTools, hass: HomeAssistant
) -> None:
    devices = await set_up_devices(hass, {"light.kitchen": "on"})

    result = await tools.ha_call_service(
        "light", "turn_off", data={"entity_id": "light.kitchen"}
    )

    assert result["target"] == {"entity_id": "light.kitchen"}
    assert result["entity_id"] == "light.kitchen"
    assert devices.targets() == ["light.kitchen"]


class TestScopeTargets:
    @pytest.mark.parametrize("member", ["device_id", "area_id", "floor_id", "label_id"])
    async def test_each_scope_member_reaches_its_entity(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        scoped: dict[str, str],
        member: str,
    ) -> None:
        result = await tools.ha_call_service(
            "light", "turn_off", target={member: scoped[member]}
        )

        assert result["success"] is True
        assert result["entity_id"] == scoped["entity_id"]
        assert result["target"] == {member: scoped[member]}
        assert _state(hass, scoped["entity_id"]).state == "off"

    async def test_a_scope_list_dispatches_every_match(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
    ) -> None:
        kitchen = area_registry.async_create("Kitchen")
        hall = area_registry.async_create("Hall")
        devices = await set_up_devices(
            hass,
            {
                "light.a_lamp": "on",
                "light.b_lamp": "on",
                "light.c_lamp": "on",
            },
        )
        for entity_id, area in (
            ("light.a_lamp", kitchen),
            ("light.b_lamp", kitchen),
            ("light.c_lamp", hall),
        ):
            _link_entity(hass, entity_id, area_id=area.id)

        result = await tools.ha_call_service(
            "light", "turn_off", target={"area_id": [kitchen.id, hall.id]}
        )

        assert sorted(devices.targets()) == [
            "light.a_lamp",
            "light.b_lamp",
            "light.c_lamp",
        ]
        assert result["entity_id"] == "light.a_lamp,light.b_lamp,light.c_lamp"

    async def test_top_level_entity_id_joins_a_scope_target(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
    ) -> None:
        kitchen = area_registry.async_create("Kitchen")
        devices = await set_up_devices(
            hass, {"light.kitchen": "on", "light.named": "on"}
        )
        _link_entity(hass, "light.kitchen", area_id=kitchen.id)

        result = await tools.ha_call_service(
            "light",
            "turn_off",
            entity_id="light.named",
            target={"area_id": kitchen.id},
        )

        assert sorted(devices.targets()) == ["light.kitchen", "light.named"]
        assert result["entity_id"] == "light.kitchen,light.named"

    async def test_a_scope_target_preserves_indirect_service_semantics(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
    ) -> None:
        """A scope target skips a cover without set_position; explicit refuses it."""
        hall = area_registry.async_create("Hall")
        devices = await set_up_devices(
            hass,
            {"cover.positional": "closed", "cover.fixed": "closed"},
            no_position={"cover.fixed"},
        )
        _link_entity(hass, "cover.positional", area_id=hall.id)
        _link_entity(hass, "cover.fixed", area_id=hall.id)

        result = await tools.ha_call_service(
            "cover",
            "set_cover_position",
            target={"area_id": hall.id},
            data={"position": 40},
        )

        assert result["success"] is True
        assert devices.targets() == ["cover.positional"]
        assert devices.calls[0].data == {"position": 40}
        assert _state(hass, "cover.positional").attributes["current_position"] == 40

        body = await rejection(
            tools,
            domain="cover",
            service="set_cover_position",
            target={"entity_id": "cover.fixed"},
            data={"position": 40},
        )
        assert body["error"]["code"] == ErrorCode.SERVICE_CALL_FAILED
        assert "does not support" in body["error"]["message"]
        assert devices.targets() == ["cover.positional"]

    async def test_a_scope_id_core_cannot_find_warns_and_dispatches_the_rest(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        scoped: dict[str, str],
    ) -> None:
        result = await tools.ha_call_service(
            "light",
            "turn_off",
            target={"area_id": [scoped["area_id"], "no_such_area"]},
        )

        assert _state(hass, scoped["entity_id"]).state == "off"
        assert any("no area no_such_area" in item for item in result["warnings"])

    async def test_a_scope_target_that_matches_nothing_is_refused(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
    ) -> None:
        devices = await set_up_devices(hass, {"light.kitchen": "on"})
        empty = area_registry.async_create("Empty room")

        error = await rejection(
            tools, domain="light", service="turn_off", target={"area_id": empty.id}
        )

        assert error["parameter"] == "target"
        assert "target matches no entities" in error["error"]["message"]
        assert "Nothing was dispatched" in error["error"]["message"]
        assert devices.calls == []


class TestExpandedTargetConfirmation:
    async def test_an_area_target_of_several_entities_skips_the_state_wait(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        kitchen = area_registry.async_create("Kitchen")
        devices = await set_up_devices(
            hass, {"light.a_lamp": "on", "light.b_lamp": "on"}
        )
        for entity_id in ("light.a_lamp", "light.b_lamp"):
            _link_entity(hass, entity_id, area_id=kitchen.id)
        waited: list[str] = []

        original_wait = tools_service.wait_for_state_change

        async def record_wait(
            client: Any, entity_id: str, *args: Any, **kwargs: Any
        ) -> Any:
            waited.append(entity_id)
            return await original_wait(client, entity_id, *args, **kwargs)

        monkeypatch.setattr(tools_service, "wait_for_state_change", record_wait)

        result = await tools.ha_call_service(
            "light", "turn_off", target={"area_id": kitchen.id}, wait=True
        )

        assert waited == []
        assert sorted(devices.targets()) == ["light.a_lamp", "light.b_lamp"]
        assert result["success"] is True
        assert "verified_state" not in result
        assert not any(
            "could not be verified" in item for item in result.get("warnings", [])
        )

    async def test_an_area_target_of_one_entity_still_confirms(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        kitchen = area_registry.async_create("Kitchen")
        await set_up_devices(hass, {"light.only_lamp": "on"})
        _link_entity(hass, "light.only_lamp", area_id=kitchen.id)
        waited: list[str] = []

        original_wait = tools_service.wait_for_state_change

        async def record_wait(
            client: Any, entity_id: str, *args: Any, **kwargs: Any
        ) -> Any:
            waited.append(entity_id)
            return await original_wait(client, entity_id, *args, **kwargs)

        monkeypatch.setattr(tools_service, "wait_for_state_change", record_wait)

        result = await tools.ha_call_service(
            "light", "turn_off", target={"area_id": kitchen.id}, wait=True
        )

        assert waited == ["light.only_lamp"]
        assert result["success"] is True


class TestExplicitExistence:
    async def test_a_single_missing_explicit_entity_is_not_found(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        devices = await set_up_devices(hass, {"light.kitchen": "on"})

        body = await rejection(
            tools,
            domain="light",
            service="turn_off",
            entity_id="light.missing",
            wait=False,
        )

        assert body["error"]["code"] == ErrorCode.ENTITY_NOT_FOUND
        assert "light.missing" in body["error"]["message"]
        assert devices.calls == []

    async def test_partial_missing_explicit_targets_drop_the_missing_with_warning(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        devices = await set_up_devices(hass, {"light.kitchen": "on"})

        result = await tools.ha_call_service(
            "light",
            "turn_off",
            target={"entity_id": ["light.kitchen", "light.missing"]},
            wait=False,
        )

        assert devices.targets() == ["light.kitchen"]
        assert result["target"] == {"entity_id": ["light.kitchen"]}
        assert any("light.missing" in item for item in result["warnings"])

    async def test_all_missing_explicit_targets_are_refused(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        devices = await set_up_devices(hass, {"light.kitchen": "on"})

        body = await rejection(
            tools,
            domain="light",
            service="turn_off",
            target={"entity_id": ["light.a", "light.b"]},
            wait=False,
        )

        assert body["parameter"] == "target"
        assert "target matches no entities" in body["error"]["message"]
        assert "light.a" in body["error"]["message"]
        assert devices.calls == []


class TestVisibilityOnTarget:
    async def test_hidden_entities_are_excluded_by_core_target_position(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        hall = area_registry.async_create("Hall")
        devices = await set_up_devices(
            hass, {"light.kitchen": "on", "light.hall": "on"}
        )
        _link_entity(hass, "light.kitchen", area_id=hall.id)
        _link_entity(hass, "light.hall", area_id=hall.id)

        async def hidden(client: Any, *, legacy_no_component: bool = False) -> set[str]:
            return {"light.hall"}

        monkeypatch.setattr(
            "ha_mcp.tools.tools_service.load_service_target_hidden", hidden
        )

        result = await tools.ha_call_service(
            "light", "turn_off", target={"area_id": hall.id}
        )

        assert devices.targets() == ["light.kitchen"]
        assert result["target"]["area_id"] == hall.id
        assert result["target"]["exclude"] == {"entity_id": ["light.hall"]}
        warnings = result.get("warnings", [])
        assert any("hid 1 target entity" in item for item in warnings)
        assert not any("light.hall" in item for item in warnings if "hid" in item)

    async def test_all_hidden_target_is_refused_without_naming_them(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        devices = await set_up_devices(hass, {"light.hall": "on"})

        async def hidden(client: Any, *, legacy_no_component: bool = False) -> set[str]:
            return {"light.hall"}

        monkeypatch.setattr(
            "ha_mcp.tools.tools_service.load_service_target_hidden", hidden
        )

        body = await rejection(
            tools, domain="light", service="turn_off", entity_id="light.hall"
        )

        assert body["parameter"] == "target"
        assert "target matches no visible entities" in body["error"]["message"]
        assert "light.hall" not in str(body)
        assert devices.calls == []


class TestTargetRefusals:
    async def test_empty_target_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(tools, domain="light", service="turn_off", target={})

        assert error["parameter"] == "target"
        assert "target is empty" in error["error"]["message"]

    @pytest.mark.parametrize(
        "target",
        [
            {"entitiy_id": "light.kitchen"},
            {"entity_id": 7},
            {"area_id": 7},
        ],
        ids=["unknown_member", "non_string_entity_id", "scope_member_not_ids"],
    )
    async def test_core_validates_the_target_shape(
        self, tools: ServiceTools, hass: HomeAssistant, target: dict[str, Any]
    ) -> None:
        devices = await set_up_devices(hass, {"light.kitchen": "on"})

        error = await rejection(
            tools, domain="light", service="turn_off", target=target
        )

        assert error["parameter"] == "target"
        assert "Home Assistant refused the target" in error["error"]["message"]
        assert "Nothing was dispatched" in error["error"]["message"]
        assert devices.calls == []

    async def test_target_with_ws_command_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools,
            ws_command="repairs/list_issues",
            target={"entity_id": "light.kitchen"},
        )

        message = error["error"]["message"]
        assert "target" in message
        assert "must be omitted when ws_command is set" in message

    async def test_target_on_a_call_without_domain_is_refused(
        self, tools: ServiceTools
    ) -> None:
        error = await rejection(tools, target={"entity_id": "light.kitchen"})

        assert "domain and service are required" in error["error"]["message"]
