"""``ha_mcp_tools/flow_step``: a flow's step from Core's own flow tools.

The command calls Core's ``config__*`` and ``repairs__*`` tools of its Home
Assistant LLM API in process. Every flow, step and refusal below is Core's,
on a real ``hass``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from homeassistant.components.llm.flow import format_result
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockUser,
    mock_platform,
)

from .._mock_flow_integration import mock_flow_integration
from .._repair_flows_core import DOMAIN as REPAIR_DOMAIN
from .._repair_flows_core import MENU, _create_fix_flow, issue_exists, raise_issue
from .._repair_flows_core import STRINGS as REPAIR_STRINGS
from ._flow_step_ws import _PROBE, _create_derivative, _step
from ._flow_step_ws import probe as probe
from ._flow_step_ws import ws as ws

_ADDED_STEP_KEYS = ("submit", "menu_option_descriptions")
_ADDED_FIELD_KEYS = ("option_labels", "field_labels")


async def _core_tool(
    hass: HomeAssistant, user: MockUser, tool: str, **args: Any
) -> dict[str, Any]:
    """What Core's own tool answers when called directly."""
    context = llm.LLMContext(
        platform="test",
        context=Context(user_id=user.id),
        language="en",
        assistant="conversation",
        device_id=None,
    )
    api = await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, context)
    result = await api.async_call_tool(llm.ToolInput(tool_name=tool, tool_args=args))
    return dict(result.data)


def _without_added(step: dict[str, Any]) -> dict[str, Any]:
    """``step`` without the keys the command adds beside Core's."""

    def fields(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for item in items:
            core = {k: v for k, v in item.items() if k not in _ADDED_FIELD_KEYS}
            if isinstance(core.get("schema"), list):
                core["schema"] = fields(core["schema"])
            out.append(core)
        return out

    core = {k: v for k, v in step.items() if k not in _ADDED_STEP_KEYS}
    if "fields" in core:
        core["fields"] = fields(core["fields"])
    return core


def _by_name(fields: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in fields}


def _open_config_flows(hass: HomeAssistant) -> list[str]:
    return [f["flow_id"] for f in hass.config_entries.flow.async_progress()]


# --- Core's helpers -------------------------------------------------------------


async def test_a_started_helper_flow_is_core_s_formatted_step_with_its_full_id(
    hass: HomeAssistant, ws: Any
) -> None:
    """The step is what Core's formatter makes of the form, under the flow's
    full id, with the flow's record and a translated select's labels; no
    ``mcp_server`` entry is needed."""
    assert not hass.config_entries.async_entries("mcp_server")

    reply = await _step(ws, action="start", kind="config", domain="derivative")

    flow_id = reply["step"]["flow_id"]
    assert flow_id in _open_config_flows(hass)
    assert reply["ok"] is True
    assert reply["flow"] == {
        "manager": "config",
        "kind": "config",
        "handler": "derivative",
        "source": "user",
        "entry_id": None,
        "subentry_id": None,
        "issue_id": None,
    }
    raw = await hass.config_entries.flow.async_init(
        "derivative", context={"source": "user"}
    )
    strings = await async_get_translations(
        hass, "en", "config", {"derivative", "homeassistant"}
    )
    titles = await async_get_translations(hass, "en", "title", {"derivative"})
    expected = format_result(
        raw,
        strings,
        "component.derivative.config",
        flow_id=flow_id,
        fallback_title=titles.get("component.derivative.title"),
    )
    assert _without_added(reply["step"]) == expected
    selectors = await async_get_translations(hass, "en", "selector", {"derivative"})
    unit_time = _by_name(reply["step"]["fields"])["unit_time"]
    prefix = "component.derivative.selector.time_unit.options."
    assert unit_time["option_labels"] == {
        option: selectors[f"{prefix}{option}"]
        for option in unit_time["selector"]["select"]["options"]
    }
    for opened in _open_config_flows(hass):
        hass.config_entries.flow.async_abort(opened)


async def test_a_section_s_object_selector_keeps_its_fields_and_their_labels(
    hass: HomeAssistant, ws: Any, hass_admin_user: MockUser
) -> None:
    """The compensation helper's second form folds its data points (an
    object selector with fields) into a section. The step is Core's answer
    for that form unchanged, and the data points' fields carry Core's labels
    (the shape of #3304: reshaping such a form by hand loses it)."""
    hass.states.async_set("sensor.raw", "1")
    started = await _step(ws, action="start", kind="config", domain="compensation")
    flow_id = started["step"]["flow_id"]

    reply = await _step(
        ws,
        action="continue",
        kind="config",
        flow_id=flow_id,
        user_input={"name": "Calibrated", "entity_id": "sensor.raw"},
    )

    step = reply["step"]
    core = await _core_tool(
        hass,
        hass_admin_user,
        "config__configure_flow",
        flow_id=f"compensation:{flow_id}",
    )
    assert _without_added(step) == {**core["result"], "flow_id": flow_id}
    section = _by_name(step["fields"])["polynomial_config"]
    assert section["type"] == "expandable"
    points = _by_name(section["schema"])["data_points"]
    object_fields = points["selector"]["object"]["fields"]
    assert set(object_fields) == {"uncompensated_value", "compensated_value"}
    selectors = await async_get_translations(hass, "en", "selector", {"compensation"})
    prefix = "component.compensation.selector.data_points.fields."
    assert points["field_labels"] == {
        name: selectors[f"{prefix}{name}.name"] for name in object_fields
    }
    await _step(ws, action="abort", kind="config", flow_id=flow_id)


async def test_core_s_refusal_comes_back_unchanged_with_the_open_flow(
    hass: HomeAssistant, ws: Any, hass_admin_user: MockUser
) -> None:
    """A menu choice sent to a form is refused by Core's tool, and its error
    reaches the caller as Core sent it."""
    started = await _step(ws, action="start", kind="config", domain="derivative")
    flow_id = started["step"]["flow_id"]

    reply = await _step(
        ws, action="continue", kind="config", flow_id=flow_id, next_step_id="user"
    )

    core = await _core_tool(
        hass,
        hass_admin_user,
        "config__configure_flow",
        flow_id=f"derivative:{flow_id}",
        next_step_id="user",
    )
    flow = reply.pop("flow")
    assert flow["handler"] == "derivative"
    refused = {"supported": True, "ok": False, "hidden_answers": []}
    assert reply == {**refused, "error": core}
    await _step(ws, action="abort", kind="config", flow_id=flow_id)

    gone = await _step(ws, action="abort", kind="config", flow_id=flow_id)

    assert gone["ok"] is False
    assert "flow" not in gone


async def test_a_finished_config_flow_names_the_entry_it_created(
    hass: HomeAssistant, ws: Any
) -> None:
    """Core's tool names the new entry by a short id; the reply and its step
    carry the entry's full id, and no record of the ended flow."""
    reply = await _create_derivative(hass, ws)

    (entry,) = hass.config_entries.async_entries("derivative")
    assert reply["step"]["type"] == "create_entry"
    assert reply["entry_id"] == reply["step"]["entry_id"] == entry.entry_id
    assert "flow" not in reply


async def test_an_options_form_shows_the_entry_s_current_values(
    hass: HomeAssistant, ws: Any
) -> None:
    """An entry's options flow is started by its full id, and its form
    suggests the values the entry holds, as Core's formatter lifts them."""
    created = await _create_derivative(hass, ws)
    entry = hass.config_entries.async_get_known_entry(created["entry_id"])

    reply = await _step(ws, action="start", kind="options", entry_id=entry.entry_id)

    assert reply["flow"]["manager"] == "options"
    assert reply["flow"]["handler"] == entry.entry_id
    rounding = _by_name(reply["step"]["fields"])["round"]
    assert rounding["suggested_value"] == entry.options["round"]
    await _step(ws, action="abort", kind="options", flow_id=reply["step"]["flow_id"])


async def test_an_abort_ends_the_flow_and_returns_core_s_abort_step(
    hass: HomeAssistant, ws: Any
) -> None:
    started = await _step(ws, action="start", kind="config", domain="derivative")
    flow_id = started["step"]["flow_id"]

    reply = await _step(ws, action="abort", kind="config", flow_id=flow_id)

    assert reply["step"] == {"flow_id": flow_id, "type": "abort", "reason": "aborted"}
    assert flow_id not in _open_config_flows(hass)
    assert "flow" not in reply


async def test_a_flow_id_core_handed_out_continues_its_flow(
    hass: HomeAssistant, ws: Any
) -> None:
    """An id in Core's own ``<domain>:<suffix>`` form is passed to Core as
    given, and the reply keeps it."""
    started = await _step(ws, action="start", kind="config", domain="derivative")
    flow_id = started["step"]["flow_id"]
    short = f"derivative:{flow_id[-6:]}"

    reply = await _step(ws, action="continue", kind="config", flow_id=short)

    assert reply["step"] == {**started["step"], "flow_id": short}
    assert reply["flow"] == started["flow"]
    await _step(ws, action="abort", kind="config", flow_id=flow_id)
    assert flow_id not in _open_config_flows(hass)


@pytest.mark.usefixtures("probe")
async def test_a_menu_carries_core_s_option_labels_and_their_descriptions(
    ws: Any,
) -> None:
    reply = await _step(ws, action="start", kind="config", domain=_PROBE)

    step = reply["step"]
    assert step["type"] == "menu"
    assert step["menu_options"] == {"named": "Name it", "wait": "Wait for it"}
    assert step["menu_option_descriptions"] == {"named": "Give the entry a name"}
    named = await _step(
        ws,
        action="continue",
        kind="config",
        flow_id=step["flow_id"],
        next_step_id="named",
    )
    # The step's own placeholders fill the label, as Core fills its texts.
    assert named["step"]["submit"] == "Create the kettle"
    await _step(ws, action="abort", kind="config", flow_id=step["flow_id"])


@pytest.mark.usefixtures("probe")
async def test_a_flow_core_opens_after_a_create_is_named_in_new_flows(
    hass: HomeAssistant, ws: Any
) -> None:
    """Core's formatter drops a result's ``next_flow``; the flow it names
    (here the new entry's first subentry) is listed with Core's record."""
    started = await _step(ws, action="start", kind="config", domain=_PROBE)
    flow_id = started["step"]["flow_id"]
    await _step(
        ws, action="continue", kind="config", flow_id=flow_id, next_step_id="named"
    )

    created = await _step(
        ws,
        action="continue",
        kind="config",
        flow_id=flow_id,
        user_input={"name": "Kitchen"},
    )

    (item,) = hass.config_entries.subentries.async_progress()
    assert created["step"]["type"] == "create_entry"
    assert started["new_flows"] == []
    assert created["new_flows"] == [
        {
            "manager": "subentries",
            "flow_id": item["flow_id"],
            "kind": "subentry",
            "handler": [created["entry_id"], "item"],
            "source": "user",
            "entry_id": None,
            "subentry_id": None,
            "issue_id": None,
            "same_target": True,
        }
    ]
    await _step(ws, action="abort", kind="subentry", flow_id=item["flow_id"])


@pytest.mark.usefixtures("probe")
async def test_a_progress_step_is_returned_without_waiting_for_it(
    hass: HomeAssistant, ws: Any
) -> None:
    """The step Core shows while its task runs is returned at once; the
    task never finishes here."""
    started = await _step(ws, action="start", kind="config", domain=_PROBE)
    flow_id = started["step"]["flow_id"]

    async with asyncio.timeout(10):
        reply = await _step(
            ws, action="continue", kind="config", flow_id=flow_id, next_step_id="wait"
        )

    assert reply["step"]["type"] == "progress"
    assert reply["step"]["progress_action"] == "waiting"
    assert reply["step"]["description"] == "Waiting for the device"
    assert reply["flow"]["handler"] == _PROBE
    await _step(ws, action="abort", kind="config", flow_id=flow_id)
    assert flow_id not in _open_config_flows(hass)


@pytest.mark.usefixtures("probe")
async def test_a_subentry_is_added_and_reconfigured_by_its_full_id(
    hass: HomeAssistant, ws: Any
) -> None:
    """Core's answer to a subentry create does not name the new subentry;
    the reply does, and that id reconfigures it."""
    entry = MockConfigEntry(domain=_PROBE)
    entry.add_to_hass(hass)
    started = await _step(
        ws,
        action="start",
        kind="subentry",
        entry_id=entry.entry_id,
        subentry_type="item",
    )
    assert started["flow"]["manager"] == "subentries"
    assert started["flow"]["handler"] == [entry.entry_id, "item"]
    assert started["step"]["submit"] == "Add item"

    created = await _step(
        ws,
        action="continue",
        kind="subentry",
        flow_id=started["step"]["flow_id"],
        user_input={"name": "Lamp"},
    )

    (subentry_id,) = entry.subentries
    assert created["step"]["type"] == "create_entry"
    assert created["subentry_id"] == subentry_id
    reconfigure = await _step(
        ws,
        action="start",
        kind="subentry",
        entry_id=entry.entry_id,
        subentry_id=subentry_id,
    )
    assert reconfigure["step"]["step_id"] == "reconfigure"
    assert reconfigure["flow"]["source"] == "reconfigure"
    assert reconfigure["flow"]["subentry_id"] == subentry_id
    done = await _step(
        ws,
        action="continue",
        kind="subentry",
        flow_id=reconfigure["step"]["flow_id"],
        user_input={"name": "Desk lamp"},
    )
    assert done["step"]["reason"] == "reconfigure_successful"
    assert entry.subentries[subentry_id].title == "Desk lamp"


# --- a Repairs fix flow ---------------------------------------------------------


@pytest.fixture
async def fixable(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """The repair test integration with its menu issue filed."""
    mock_flow_integration(hass, REPAIR_DOMAIN, tmp_path, monkeypatch, REPAIR_STRINGS)
    mock_platform(
        hass,
        f"{REPAIR_DOMAIN}.repairs",
        Mock(async_create_fix_flow=_create_fix_flow),
    )
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, REPAIR_DOMAIN, {})
    raise_issue(hass, MENU)
    yield


@pytest.mark.usefixtures("fixable")
async def test_a_fix_flow_is_started_and_finished_through_core_s_repair_tools(
    hass: HomeAssistant, ws: Any
) -> None:
    reply = await _step(
        ws, action="start", kind="repair", domain=REPAIR_DOMAIN, issue_id=MENU
    )

    step = reply["step"]
    manager = repairs_flow_manager(hass)
    assert manager is not None
    assert step["flow_id"] in [f["flow_id"] for f in manager.async_progress()]
    assert reply["flow"]["manager"] == "repairs"
    assert reply["flow"]["issue_id"] == MENU
    assert step["menu_options"]["replace"] == "Replace the kettle"
    assert step["menu_option_descriptions"] == {"replace": "Order a new one"}
    fixed = await _step(
        ws,
        action="continue",
        kind="repair",
        flow_id=step["flow_id"],
        next_step_id="replace",
    )
    assert fixed["step"]["type"] == "create_entry"
    assert not issue_exists(hass, MENU)


async def test_cores_short_parent_id_names_a_subentry_like_the_full_one(
    hass: HomeAssistant, ws: Any, probe: None
) -> None:
    """Core hands out ``<domain>:<suffix>`` entry ids. A subentry flow started
    under one names the subentry it adds on its first step, and reconfigures a
    subentry given by its full id."""
    entry = MockConfigEntry(domain=_PROBE)
    entry.add_to_hass(hass)
    short = f"{_PROBE}:{entry.entry_id[-6:]}"

    created = await _step(
        ws, action="start", kind="subentry", entry_id=short, subentry_type="instant"
    )
    (subentry_id,) = entry.subentries
    reconfigure = await _step(
        ws, action="start", kind="subentry", entry_id=short, subentry_id=subentry_id
    )
    await _step(
        ws, action="abort", kind="subentry", flow_id=reconfigure["step"]["flow_id"]
    )

    assert created["step"]["type"] == "create_entry"
    assert created["subentry_id"] == subentry_id
    assert reconfigure["step"]["step_id"] == "reconfigure"


async def test_two_subentries_added_together_are_each_named(
    hass: HomeAssistant, ws: Any, probe: None
) -> None:
    """The reply names the subentry by what the parent gained during the
    call, so two commands for one parent must not overlap."""
    entry = MockConfigEntry(domain=_PROBE)
    entry.add_to_hass(hass)
    command = {
        "type": "ha_mcp_tools/flow_step",
        "action": "start",
        "kind": "subentry",
        "entry_id": entry.entry_id,
        "subentry_type": "instant",
    }

    # Both are sent before either answer is read.
    await ws.send_json_auto_id(command)
    await ws.send_json_auto_id(command)
    replies = [await ws.receive_json(), await ws.receive_json()]

    named = {reply["result"]["subentry_id"] for reply in replies}
    assert named == set(entry.subentries)
    assert len(named) == 2
