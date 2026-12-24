"""``ha_config_set_label(areas=...)`` on real Core (issue #2455).

Agents create a label and stick it on rooms in one call. Assignment is
additive (an area keeps its other labels); replacing the set is
``ha_set_area_or_floor(kind="area", labels=...)``. Every registry row, reply
and refusal here is Core's.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from typing import Any
from unittest.mock import Mock

import pytest
from homeassistant.components import websocket_api
from homeassistant.components.websocket_api.const import ERR_HOME_ASSISTANT_ERROR
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component

from ha_mcp.backup_manager import get_backup_manager
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings, reset_global_settings
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.tools_labels import LabelTools

from .._command_faults import (
    dropped_on,
    pooled_socket,
    received,
    registry_lookup_failing,
    unanswered,
)
from .._held_command import held_command
from .._switched_states import set_up_call_action
from .._tool_errors import rejected_call_body
from .._ws_transport import abort_transport

AREA_UPDATE = "config/area_registry/update"
AREA_LIST = "config/area_registry/list"


@pytest.fixture
async def config_commands(hass: HomeAssistant) -> None:
    """Core's ``config`` commands, which hold the registries' WebSocket API."""
    assert await async_setup_component(hass, "config", {})


@pytest.fixture
def labels(config_commands: None, core_client: HomeAssistantClient) -> LabelTools:
    return LabelTools(core_client)


@asynccontextmanager
async def update_held_for(
    hass: HomeAssistant, area_id: str
) -> AsyncIterator[asyncio.Event]:
    """Core holds the area update of ``area_id`` until the block ends, then
    answers it; the yielded event is set once that update has arrived."""
    core_handler, schema = hass.data[websocket_api.DOMAIN][AREA_UPDATE]
    arrived, release = asyncio.Event(), asyncio.Event()

    async def hold(core: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
        if msg["area_id"] == area_id:
            arrived.set()
            await release.wait()
        core_handler(core, connection, msg)

    websocket_api.async_register_command(
        hass, AREA_UPDATE, websocket_api.async_response(hold), schema
    )
    try:
        yield arrived
    finally:
        release.set()
        await hass.async_block_till_done()
        websocket_api.async_register_command(hass, AREA_UPDATE, core_handler, schema)


async def test_create_with_areas_adds_the_label_and_keeps_existing_ones(
    labels: LabelTools,
    area_registry: ar.AreaRegistry,
    label_registry: lr.LabelRegistry,
) -> None:
    existing = label_registry.async_create("Existing")
    kitchen = area_registry.async_create("Kitchen", labels={existing.label_id})

    result = await labels.ha_config_set_label(name="Site Home", areas=[kitchen.id])

    assert result["label_id"] == "site_home"
    assert label_registry.async_get_label("site_home") is not None
    assert result["assigned_areas"] == [kitchen.id]
    stored = area_registry.async_get_area(kitchen.id)
    assert stored is not None
    assert stored.labels == {existing.label_id, "site_home"}


async def test_core_refuses_an_unknown_area_before_the_label_is_created(
    hass: HomeAssistant,
    config_commands: None,
    component_core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
    label_registry: lr.LabelRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A typo leaves no half-done label behind, and every one is named. It is no
    fault of the component, so the log has no warning about one."""
    await set_up_call_action(hass)
    kitchen = area_registry.async_create("Kitchen")

    error = await rejected_call_body(
        LabelTools(component_core_client).ha_config_set_label(
            name="Site Home", areas=["ghost_room", kitchen.id, "phantom"]
        )
    )

    assert error["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert "Area 'ghost_room' not found" in error["error"]["message"]
    assert [p["context"]["area_id"] for p in error["problems"]] == [
        "ghost_room",
        "phantom",
    ]
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("custom_components.ha_mcp_tools")
        and r.levelno >= logging.WARNING
    ]
    assert not label_registry.labels


@pytest.mark.parametrize("fault", ["lost", "crash"])
async def test_no_answer_about_an_area_is_not_an_unknown_area(
    hass: HomeAssistant,
    config_commands: None,
    component_core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
    label_registry: lr.LabelRegistry,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """A lost connection or a crash in Core's tool says nothing about the area,
    so it is not reported as a typo, and no label is written."""
    await set_up_call_action(hass)
    kitchen = area_registry.async_create("Kitchen")
    socket = await pooled_socket(component_core_client)
    if fault == "crash":
        monkeypatch.setattr(
            ar.AreaRegistry, "async_get_area", Mock(side_effect=KeyError("floor_id"))
        )
    lost = dropped_on(hass, "ha_mcp_tools/llm_tool_call", socket)

    with lost if fault == "lost" else nullcontext():
        error = await rejected_call_body(
            LabelTools(component_core_client).ha_config_set_label(
                name="Site Home", areas=[kitchen.id, "ghost_room"]
            )
        )

    assert error["error"]["code"] != "RESOURCE_NOT_FOUND"
    assert "problems" not in error
    assert not label_registry.labels


async def test_the_label_goes_to_the_area_core_found(
    hass: HomeAssistant,
    config_commands: None,
    component_core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
) -> None:
    """Core's area tool trims the ID it is given; the update takes it exactly."""
    await set_up_call_action(hass)
    kitchen = area_registry.async_create("Kitchen")

    result = await LabelTools(component_core_client).ha_config_set_label(
        name="Site Home", areas=[f" {kitchen.id} "]
    )

    assert result["assigned_areas"] == [kitchen.id]
    stored = area_registry.async_get_area(kitchen.id)
    assert stored is not None
    assert stored.labels == {"site_home"}


async def test_without_the_component_an_unknown_area_is_named_after_the_label(
    labels: LabelTools, area_registry: ar.AreaRegistry
) -> None:
    """Only the component can have Core check the areas first, so the error says
    what was written and how to get that check."""
    kitchen = area_registry.async_create("Kitchen")

    error = await rejected_call_body(
        labels.ha_config_set_label(name="Site Home", areas=[kitchen.id, "ghost_room"])
    )

    assert error["partial"] is True
    assert error["assigned_areas"] == [kitchen.id]
    assert error["area_id"] == "ghost_room"
    assert COMPONENT_INSTALL_HINT in error["error"]["message"]


async def test_a_refused_assignment_keeps_cores_code(
    hass: HomeAssistant, labels: LabelTools, area_registry: ar.AreaRegistry
) -> None:
    kitchen = area_registry.async_create("Kitchen")

    with registry_lookup_failing(hass, AREA_UPDATE):
        error = await rejected_call_body(
            labels.ha_config_set_label(name="Site Home", areas=[kitchen.id])
        )

    assert error["ha_error_code"] == ERR_HOME_ASSISTANT_ERROR


async def test_empty_area_id_is_refused_before_anything_is_sent(
    labels: LabelTools, sent: Any
) -> None:
    error = await rejected_call_body(labels.ha_config_set_label(name="X", areas=[""]))

    assert error["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    sent.assert_not_called()


async def test_area_that_already_has_the_label_is_not_rewritten(
    hass: HomeAssistant,
    labels: LabelTools,
    area_registry: ar.AreaRegistry,
    label_registry: lr.LabelRegistry,
) -> None:
    label = label_registry.async_create("Site Home")
    kitchen = area_registry.async_create("Kitchen", labels={label.label_id})

    with received(hass, AREA_UPDATE) as seen:
        result = await labels.ha_config_set_label(
            name="Site Home", label_id=label.label_id, areas=[kitchen.id]
        )

    assert result["assigned_areas"] == [kitchen.id]
    assert seen[AREA_UPDATE] == []


async def test_omitted_areas_leave_the_area_registry_alone(
    hass: HomeAssistant, labels: LabelTools
) -> None:
    with received(hass, AREA_LIST, AREA_UPDATE) as seen:
        result = await labels.ha_config_set_label(name="Site Home")

    assert "assigned_areas" not in result
    assert seen == {AREA_LIST: [], AREA_UPDATE: []}


async def test_empty_areas_list_assigns_nothing(
    hass: HomeAssistant, labels: LabelTools
) -> None:
    with received(hass, AREA_LIST, AREA_UPDATE) as seen:
        result = await labels.ha_config_set_label(name="Site Home", areas=[])

    assert result["assigned_areas"] == []
    assert seen == {AREA_LIST: [], AREA_UPDATE: []}


async def test_refused_area_update_reports_the_areas_already_done(
    hass: HomeAssistant, labels: LabelTools, area_registry: ar.AreaRegistry
) -> None:
    """The label and the first area are written when Core refuses the second
    update; the error says so, so the caller does not redo them."""
    kitchen = area_registry.async_create("Kitchen")
    living = area_registry.async_create("Living")

    async with update_held_for(hass, living.id) as arrived:
        call = asyncio.create_task(
            labels.ha_config_set_label(name="Site Home", areas=[kitchen.id, living.id])
        )
        await arrived.wait()
        area_registry.async_delete(living.id)
    error = await rejected_call_body(call)

    assert error["error"]["code"] == "SERVICE_CALL_FAILED"
    assert error["partial"] is True
    assert error["assigned_areas"] == [kitchen.id]
    assert error["label_id"] == "site_home"
    assert error["area_id"] == living.id


async def test_dropped_connection_during_assign_stays_a_connection_error(
    hass: HomeAssistant,
    labels: LabelTools,
    core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
) -> None:
    """Reported as a refusal, a dropped connection would hide the one recovery
    that helps; the label is written, so retrying must not recreate it."""
    kitchen = area_registry.async_create("Kitchen")
    living = area_registry.async_create("Living")

    async with update_held_for(hass, living.id) as arrived:
        call = asyncio.create_task(
            labels.ha_config_set_label(name="Site Home", areas=[kitchen.id, living.id])
        )
        await arrived.wait()
        abort_transport(await pooled_socket(core_client))
        error = await rejected_call_body(call)

    assert error["error"]["code"] == "CONNECTION_FAILED"
    assert error["partial"] is True
    assert error["assigned_areas"] == [kitchen.id]
    assert error["label_id"] == "site_home"
    assert error["area_id"] == living.id
    assert any("do not recreate the label" in s for s in error["error"]["suggestions"])


async def test_unanswered_area_update_stays_a_timeout(
    hass: HomeAssistant,
    labels: LabelTools,
    area_registry: ar.AreaRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kitchen = area_registry.async_create("Kitchen")

    async with unanswered(hass, AREA_UPDATE, monkeypatch):
        error = await rejected_call_body(
            labels.ha_config_set_label(name="Site Home", areas=[kitchen.id])
        )

    assert error["error"]["code"] == "CONNECTION_TIMEOUT"
    assert error["partial"] is True
    assert error["assigned_areas"] == []


async def test_cancelled_call_during_assign_is_not_swallowed(
    hass: HomeAssistant, labels: LabelTools, area_registry: ar.AreaRegistry
) -> None:
    kitchen = area_registry.async_create("Kitchen")

    async with held_command(hass, AREA_UPDATE) as held:
        call = asyncio.create_task(
            labels.ha_config_set_label(name="Site Home", areas=[kitchen.id])
        )
        await held.arrived.wait()
        call.cancel()
        await asyncio.wait([call])
        assert call.cancelled()


async def test_label_added_to_a_later_area_meanwhile_is_kept(
    hass: HomeAssistant,
    labels: LabelTools,
    area_registry: ar.AreaRegistry,
    label_registry: lr.LabelRegistry,
) -> None:
    """Each area is read again right before its update, so a label another
    client adds while the call runs is not overwritten."""
    kitchen = area_registry.async_create("Kitchen")
    living = area_registry.async_create("Living")
    late = label_registry.async_create("Late")

    async with update_held_for(hass, kitchen.id) as arrived:
        call = asyncio.create_task(
            labels.ha_config_set_label(name="Site Home", areas=[kitchen.id, living.id])
        )
        await arrived.wait()
        area_registry.async_update(living.id, labels={late.label_id})
    await asyncio.wait([call])
    call.result()

    stored = area_registry.async_get_area(living.id)
    assert stored is not None
    assert stored.labels == {late.label_id, "site_home"}


async def test_target_areas_are_snapshotted_before_the_assign(
    labels: LabelTools,
    core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label restore cannot undo area assignments, so each area is backed
    up before the label lands on it."""
    monkeypatch.setenv("ENABLE_AUTO_BACKUP", "true")
    reset_global_settings()
    kitchen = area_registry.async_create("Kitchen")

    await labels.ha_config_set_label(name="Site Home", areas=[kitchen.id])

    manager = get_backup_manager(core_client, get_global_settings())
    (snapshot,) = manager.list_snapshots(domain="area_or_floor")
    assert snapshot["entity_id"] == f"area:{kitchen.id}"
    assert manager.read_snapshot(snapshot["name"])["config"]["labels"] == []
