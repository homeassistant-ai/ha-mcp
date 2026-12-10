"""ha_call_service takes Home Assistant's target block (#2632).

``target`` is the shape the WebSocket ``call_service`` takes. Core expands a
device, area, floor or label member to its entities, so the call reaches every
match; a target that matches nothing is refused instead of dispatched at
nothing. The top-level ``entity_id`` parameter keeps winning over
``target.entity_id``, the rule that already applies to ``entity_id`` in
``data``.

Every service below is registered on the real ``hass``, and every expansion is
Core's own ``extract_from_target``, so the payload the tests read is the one
Core actually received.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import tools_service as tools_module
from ha_mcp.tools.tools_service import ServiceTools

from ._core_setup import add_test_entry
from ._tool_errors import rejected_call_body


@pytest.fixture
def tools(core_client: HomeAssistantClient) -> ServiceTools:
    return ServiceTools(core_client, None)


def _register_recorder(hass: HomeAssistant, calls: list[dict[str, Any]]) -> None:
    """``test.record``: keep the call's data and change no state.

    A service name outside ``_STATE_CHANGING_SERVICES`` keeps the call on the
    REST path with no confirmation wait, so ``calls`` holds the exact payload.
    """

    async def record(call: ServiceCall) -> None:
        calls.append(dict(call.data))

    hass.services.async_register("test", "record", record)


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """The config entry the test device belongs to."""
    return add_test_entry(hass)


@pytest.fixture
def scoped(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    floor_registry: fr.FloorRegistry,
    label_registry: lr.LabelRegistry,
) -> dict[str, str]:
    """One entity, reachable through each of the four scope members.

    A floor holds an area, the area holds a device, the device holds the entity,
    and the entity carries a label: every member resolves to the same entity by
    a different route.
    """
    floor = floor_registry.async_create("Ground")
    area = area_registry.async_create("Kitchen", floor_id=floor.floor_id)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "kitchen")},
    )
    device_registry.async_update_device(device.id, area_id=area.id)
    label = label_registry.async_create("Night")
    entry = entity_registry.async_get_or_create("test", "record", "kitchen_lamp")
    entity_registry.async_update_entity(
        entry.entity_id, device_id=device.id, labels={label.label_id}
    )
    hass.states.async_set(entry.entity_id, "on")
    return {
        "entity_id": entry.entity_id,
        "device_id": device.id,
        "area_id": area.id,
        "floor_id": floor.floor_id,
        "label_id": label.label_id,
    }


async def rejection(tools: ServiceTools, **kwargs: Any) -> dict[str, Any]:
    """The structured body of an ``ha_call_service`` call that is refused."""
    return await rejected_call_body(tools.ha_call_service(**kwargs))


class TestTargetReachesTheService:
    async def test_target_entity_id_is_the_dispatched_target(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        result = await tools.ha_call_service(
            "test", "record", target={"entity_id": "test.x"}
        )

        assert result["success"] is True
        assert result["entity_id"] == "test.x"
        assert calls == [{"entity_id": "test.x"}]

    async def test_entity_id_parameter_wins_over_target(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        await tools.ha_call_service(
            "test",
            "record",
            entity_id="test.winner",
            target={"entity_id": "test.loser"},
        )

        assert calls == [{"entity_id": "test.winner"}]

    async def test_target_list_is_joined_the_way_the_parameter_is(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        await tools.ha_call_service(
            "test", "record", target={"entity_id": ["test.a", "test.b"]}
        )

        assert calls == [{"entity_id": "test.a,test.b"}]

    async def test_target_and_data_together_reach_core(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        await tools.ha_call_service(
            "test",
            "record",
            target={"entity_id": "test.x"},
            data={"mode": "fast"},
        )

        assert calls == [{"mode": "fast", "entity_id": "test.x"}]


class TestScopeTargetsExpandThroughCore:
    @pytest.mark.parametrize("member", ["device_id", "area_id", "floor_id", "label_id"])
    async def test_each_scope_member_reaches_its_entities(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        scoped: dict[str, str],
        member: str,
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        result = await tools.ha_call_service(
            "test", "record", target={member: scoped[member]}
        )

        assert calls == [{"entity_id": scoped["entity_id"]}]
        assert result["entity_id"] == scoped["entity_id"]
        assert result["success"] is True

    async def test_a_scope_list_dispatches_every_match(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
        entity_registry: er.EntityRegistry,
    ) -> None:
        kitchen = area_registry.async_create("Kitchen")
        hall = area_registry.async_create("Hall")
        ids: list[str] = []
        for object_id, area in (
            ("a_lamp", kitchen),
            ("b_lamp", kitchen),
            ("c_lamp", hall),
        ):
            entry = entity_registry.async_get_or_create("test", "record", object_id)
            entity_registry.async_update_entity(entry.entity_id, area_id=area.id)
            hass.states.async_set(entry.entity_id, "on")
            ids.append(entry.entity_id)
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        result = await tools.ha_call_service(
            "test", "record", target={"area_id": [kitchen.id, hall.id]}
        )

        target = ",".join(sorted(ids))
        assert calls == [{"entity_id": target}]
        assert result["entity_id"] == target

    async def test_the_entity_id_parameter_joins_a_scope_target(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        scoped: dict[str, str],
        entity_registry: er.EntityRegistry,
    ) -> None:
        named = entity_registry.async_get_or_create("test", "record", "named")
        hass.states.async_set(named.entity_id, "on")
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        await tools.ha_call_service(
            "test",
            "record",
            entity_id=named.entity_id,
            target={"area_id": scoped["area_id"]},
        )

        assert calls == [{"entity_id": f"{named.entity_id},{scoped['entity_id']}"}]

    async def test_a_scope_id_core_cannot_find_warns_and_dispatches_the_rest(
        self, tools: ServiceTools, hass: HomeAssistant, scoped: dict[str, str]
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        result = await tools.ha_call_service(
            "test", "record", target={"area_id": [scoped["area_id"], "no_such_area"]}
        )

        assert calls == [{"entity_id": scoped["entity_id"]}]
        assert any("no area no_such_area" in item for item in result["warnings"])

    async def test_a_scope_target_that_matches_nothing_is_refused(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
    ) -> None:
        empty = area_registry.async_create("Empty room")
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        error = await rejection(
            tools, domain="test", service="record", target={"area_id": empty.id}
        )

        assert error["parameter"] == "target"
        assert "target matches no entities" in error["error"]["message"]
        assert calls == []


class TestExpandedTargetConfirmation:
    """A scope target of several entities has no single entity to confirm."""

    @staticmethod
    def _register_turn_on(hass: HomeAssistant, calls: list[dict[str, Any]]) -> None:
        async def turn_on(call: ServiceCall) -> None:
            calls.append(dict(call.data))

        hass.services.async_register("light", "turn_on", turn_on)

    @staticmethod
    def _lamp(
        hass: HomeAssistant,
        entity_registry: er.EntityRegistry,
        object_id: str,
        area_id: str,
    ) -> str:
        entry = entity_registry.async_get_or_create("light", "test", object_id)
        entity_registry.async_update_entity(entry.entity_id, area_id=area_id)
        hass.states.async_set(entry.entity_id, "off")
        return entry.entity_id

    async def test_an_area_target_of_several_entities_skips_the_state_wait(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
        entity_registry: er.EntityRegistry,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        kitchen = area_registry.async_create("Kitchen")
        lamps = [
            self._lamp(hass, entity_registry, name, kitchen.id)
            for name in ("a_lamp", "b_lamp")
        ]
        calls: list[dict[str, Any]] = []
        self._register_turn_on(hass, calls)
        waited: list[str] = []

        async def never_waits(*args: Any, **kwargs: Any) -> Any:
            waited.append(str(args))
            raise AssertionError("a multi-entity target must not be state-confirmed")

        monkeypatch.setattr(tools_module, "wait_for_state_change", never_waits)

        result = await tools.ha_call_service(
            "light", "turn_on", target={"area_id": kitchen.id}, wait=True
        )

        assert waited == []
        assert calls == [{"entity_id": ",".join(sorted(lamps))}]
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
        entity_registry: er.EntityRegistry,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        kitchen = area_registry.async_create("Kitchen")
        lamp = self._lamp(hass, entity_registry, "only_lamp", kitchen.id)
        calls: list[dict[str, Any]] = []
        self._register_turn_on(hass, calls)
        waited: list[str] = []

        async def reaches_on(*args: Any, **kwargs: Any) -> dict[str, Any]:
            waited.append(str(args))
            return {"state": "on"}

        monkeypatch.setattr(tools_module, "wait_for_state_change", reaches_on)

        result = await tools.ha_call_service(
            "light", "turn_on", target={"area_id": kitchen.id}, wait=True
        )

        assert waited != []
        assert calls == [{"entity_id": lamp}]
        assert result["verified_state"] == "on"


class TestTargetRefusals:
    async def test_empty_target_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(tools, domain="test", service="record", target={})

        assert error["parameter"] == "target"
        assert "target is empty" in error["error"]["message"]

    async def test_empty_entity_id_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools, domain="test", service="record", target={"entity_id": ""}
        )

        assert error["parameter"] == "target"
        assert "target.entity_id is empty" in error["error"]["message"]

    async def test_unknown_member_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools,
            domain="test",
            service="record",
            target={"entitiy_id": "test.x"},
        )

        assert error["parameter"] == "target"
        assert "target does not take entitiy_id" in error["error"]["message"]

    async def test_non_string_entity_id_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools, domain="test", service="record", target={"entity_id": 7}
        )

        assert error["parameter"] == "target"
        message = error["error"]["message"]
        assert "must be a string or a list of strings" in message

    async def test_scope_member_must_hold_ids(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools, domain="test", service="record", target={"area_id": 7}
        )

        assert error["parameter"] == "target"
        assert (
            "target.area_id must be an ID or a list of IDs" in error["error"]["message"]
        )

    async def test_target_with_ws_command_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools,
            ws_command="repairs/list_issues",
            target={"entity_id": "test.x"},
        )

        message = error["error"]["message"]
        assert "target" in message
        assert "must be omitted when ws_command is set" in message

    async def test_target_on_a_call_without_domain_is_refused(
        self, tools: ServiceTools
    ) -> None:
        error = await rejection(tools, target={"entity_id": "test.x"})

        assert "domain and service are required" in error["error"]["message"]
