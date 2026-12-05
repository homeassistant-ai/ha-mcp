"""``ha_mcp_tools/flow_step``: a flow's step from Core's own flow tools.

The command calls Core's ``config__*`` and ``repairs__*`` tools of its Home
Assistant LLM API in process. Every flow, step and refusal below is Core's,
on a real ``hass``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import voluptuous as vol
from homeassistant.components.llm.flow import format_result
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    FlowType,
    SubentryFlowContext,
    SubentryFlowResult,
)
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import llm
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    MockUser,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from custom_components.ha_mcp_tools import flow_step

from ._component_core import ws_result
from ._mock_flow_integration import mock_flow_integration
from ._repair_flows_core import DOMAIN as REPAIR_DOMAIN
from ._repair_flows_core import MENU, _create_fix_flow, issue_exists, raise_issue
from ._repair_flows_core import STRINGS as REPAIR_STRINGS

_ADDED_STEP_KEYS = ("submit", "menu_option_descriptions")
_ADDED_FIELD_KEYS = ("option_labels", "field_labels")


@pytest.fixture
async def ws(hass: HomeAssistant, component_ws: Any) -> Any:
    """The component's commands on a ``hass`` that serves Core's flow tools."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "llm", {})
    return component_ws


async def _step(ws: Any, **params: Any) -> dict[str, Any]:
    reply: dict[str, Any] = await ws_result(ws, "ha_mcp_tools/flow_step", **params)
    return reply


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
    assert reply == {"supported": True, "ok": False, "error": core}
    await _step(ws, action="abort", kind="config", flow_id=flow_id)

    gone = await _step(ws, action="abort", kind="config", flow_id=flow_id)

    assert gone["ok"] is False
    assert "flow" not in gone


async def _create_derivative(hass: HomeAssistant, ws: Any) -> dict[str, Any]:
    hass.states.async_set("sensor.energy", "1", {"unit_of_measurement": "kWh"})
    started = await _step(ws, action="start", kind="config", domain="derivative")
    reply = await _step(
        ws,
        action="continue",
        kind="config",
        flow_id=started["step"]["flow_id"],
        user_input={
            "name": "Energy rate",
            "source": "sensor.energy",
            "round": 2,
            "time_window": {"minutes": 5},
            "unit_time": "h",
        },
    )
    await hass.async_block_till_done()
    return reply


async def test_a_finished_config_flow_names_the_entry_it_created(
    hass: HomeAssistant, ws: Any
) -> None:
    """Core's tool names the new entry by a short id; the reply carries the
    entry's full id, and no record of the ended flow."""
    reply = await _create_derivative(hass, ws)

    (entry,) = hass.config_entries.async_entries("derivative")
    assert reply["step"]["type"] == "create_entry"
    assert reply["entry_id"] == entry.entry_id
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


# --- an integration with a menu, progress and subentries ------------------------

_PROBE = "flow_step_probe"
_PROBE_STRINGS = {
    "config": {
        "step": {
            "user": {
                "menu_options": {"named": "Name it", "wait": "Wait for it"},
                "menu_option_descriptions": {"named": "Give the entry a name"},
            },
            "named": {"data": {"name": "Name"}, "submit": "Create {device}"},
        },
        "progress": {"waiting": "Waiting for the device"},
    },
    "config_subentries": {
        "item": {
            "step": {
                "user": {"data": {"name": "Name"}, "submit": "Add item"},
                "reconfigure": {"data": {"name": "Name"}},
            }
        }
    },
}
_NAME = vol.Schema({vol.Required("name"): str})


class _ItemFlow(ConfigSubentryFlow):
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is not None:
            return self.async_create_entry(title=user_input["name"], data=user_input)
        return self.async_show_form(step_id="user", data_schema=_NAME)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=user_input["name"],
                data=user_input,
            )
        return self.async_show_form(step_id="reconfigure", data_schema=_NAME)


class _InstantItemFlow(_ItemFlow):
    """Adds its item on the first step, without a form."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return self.async_create_entry(title="Instant", data={})


class _ProbeFlow(ConfigFlow):
    VERSION = 1
    never_done: asyncio.Event | None = None

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {"item": _ItemFlow, "instant": _InstantItemFlow}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["named", "wait"])

    async def async_step_named(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title=user_input["name"], data={})
        return self.async_show_form(
            step_id="named",
            data_schema=_NAME,
            description_placeholders={"device": "the kettle"},
        )

    async def async_step_wait(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self.never_done = asyncio.Event()
        return self.async_show_progress(
            step_id="wait",
            progress_action="waiting",
            progress_task=self.hass.async_create_task(self.never_done.wait()),
        )

    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Open the new entry's first item, as Core's ``scrape`` does."""
        item = await self.hass.config_entries.subentries.async_init(
            (result["result"].entry_id, "item"),
            context=SubentryFlowContext(source=SOURCE_USER),
        )
        result["next_flow"] = (FlowType.CONFIG_SUBENTRIES_FLOW, item["flow_id"])
        return result


@pytest.fixture
def probe(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    mock_flow_integration(hass, _PROBE, tmp_path, monkeypatch, _PROBE_STRINGS)
    with mock_config_flow(_PROBE, _ProbeFlow):
        yield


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


_RELOADED = "ha_mcp_reload_probe"


class _ReloadFlow(ConfigFlow):
    VERSION = 1

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(), data_updates=user_input
            )
        return self.async_show_form(step_id="reconfigure", data_schema=_NAME)


async def test_a_finished_reconfigure_reports_the_entry_after_core_s_reload(
    hass: HomeAssistant, ws: Any
) -> None:
    """Core answers a reconfigure before the reload it queued has run; a
    reply read then would report the entry mid-reload."""

    async def set_up(hass: HomeAssistant, entry: ConfigEntry) -> None:
        await asyncio.sleep(0.2)

    async def unload(hass: HomeAssistant, entry: ConfigEntry) -> None:
        return None

    mock_integration(
        hass, MockModule(_RELOADED, async_setup_entry=set_up, async_unload_entry=unload)
    )
    mock_platform(hass, f"{_RELOADED}.config_flow")
    entry = MockConfigEntry(domain=_RELOADED, data={"name": "old"})
    entry.add_to_hass(hass)
    with mock_config_flow(_RELOADED, _ReloadFlow):
        assert await hass.config_entries.async_setup(entry.entry_id)
        started = await _step(
            ws, action="start", kind="reconfigure", entry_id=entry.entry_id
        )
        assert "entry" not in started

        finished = await _step(
            ws,
            action="continue",
            kind="reconfigure",
            flow_id=started["step"]["flow_id"],
            user_input={"name": "new"},
        )

    assert finished["step"]["type"] == "abort"
    assert finished["entry"] == {
        "entry_id": entry.entry_id,
        "state": "loaded",
        "updated": True,
    }
    assert entry.data == {"name": "new"}


class _ReconfiguresAtOnce(ConfigFlow):
    VERSION = 1

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_update_reload_and_abort(
            self._get_reconfigure_entry(), data_updates={"name": "new"}
        )


async def test_a_reconfigure_that_finishes_on_its_first_step_reports_the_entry(
    hass: HomeAssistant, ws: Any
) -> None:
    """No open flow names the entry then, so it is taken from the start."""

    async def set_up(hass: HomeAssistant, entry: ConfigEntry) -> None:
        return None

    async def unload(hass: HomeAssistant, entry: ConfigEntry) -> None:
        return None

    mock_integration(
        hass, MockModule(_RELOADED, async_setup_entry=set_up, async_unload_entry=unload)
    )
    mock_platform(hass, f"{_RELOADED}.config_flow")
    entry = MockConfigEntry(domain=_RELOADED, data={"name": "old"})
    entry.add_to_hass(hass)
    with mock_config_flow(_RELOADED, _ReconfiguresAtOnce):
        assert await hass.config_entries.async_setup(entry.entry_id)
        finished = await _step(
            ws, action="start", kind="reconfigure", entry_id=entry.entry_id
        )

    assert finished["step"]["type"] == "abort"
    assert finished["entry"] == {
        "entry_id": entry.entry_id,
        "state": "loaded",
        "updated": True,
    }


async def test_an_options_flow_is_answered_and_reports_the_entry_after(
    hass: HomeAssistant, ws: Any
) -> None:
    """An options flow is continued by its full id, and the finished flow
    names the entry, its state after the reload and that it changed."""
    created = await _create_derivative(hass, ws)
    started = await _step(
        ws, action="start", kind="options", entry_id=created["entry_id"]
    )
    answer = {
        field["name"]: field.get("suggested_value", field.get("default"))
        for field in started["step"]["fields"]
        if "suggested_value" in field or "default" in field
    }

    reply = await _step(
        ws,
        action="continue",
        kind="options",
        flow_id=started["step"]["flow_id"],
        user_input={**answer, "round": 4},
    )

    entry = hass.config_entries.async_get_known_entry(created["entry_id"])
    assert reply["step"]["type"] == "create_entry"
    assert entry.options["round"] == 4
    assert reply["entry"] == {
        "entry_id": entry.entry_id,
        "state": "loaded",
        "updated": True,
    }


async def test_an_argument_core_s_tool_refuses_comes_back_with_the_open_flow(
    ws: Any,
) -> None:
    """Core's tool raises for an argument its schema refuses; the reply is a
    refusal with the exception's class and text, not a failed command."""
    started = await _step(ws, action="start", kind="config", domain="derivative")
    flow_id = started["step"]["flow_id"]

    reply = await _step(
        ws, action="continue", kind="config", flow_id=flow_id, next_step_id=""
    )

    assert reply["ok"] is False
    assert reply["error"]["error"] == "MultipleInvalid"
    assert "next_step_id" in reply["error"]["error_text"]
    assert reply["flow"]["handler"] == "derivative"
    await _step(ws, action="abort", kind="config", flow_id=flow_id)


async def test_a_start_core_aborts_at_once_is_its_abort_step(
    hass: HomeAssistant, ws: Any
) -> None:
    MockConfigEntry(domain="sun").add_to_hass(hass)

    reply = await _step(ws, action="start", kind="config", domain="sun")

    assert reply["ok"] is True
    assert reply["step"]["type"] == "abort"
    assert reply["step"]["reason"] == "single_instance_allowed"
    assert "flow" not in reply


@pytest.mark.usefixtures("probe")
async def test_a_subentry_flow_whose_entry_was_removed_is_still_aborted(
    hass: HomeAssistant, ws: Any
) -> None:
    """Core keeps such a flow open; without an id Core accepts it could not
    be ended until Home Assistant restarts."""
    entry = MockConfigEntry(domain=_PROBE)
    entry.add_to_hass(hass)
    started = await _step(
        ws,
        action="start",
        kind="subentry",
        entry_id=entry.entry_id,
        subentry_type="item",
    )
    flow_id = started["step"]["flow_id"]
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.config_entries.subentries.async_progress()

    reply = await _step(ws, action="abort", kind="subentry", flow_id=flow_id)

    assert reply["ok"] is True
    assert hass.config_entries.subentries.async_progress() == []


async def test_a_reload_that_fails_reports_core_s_reason_and_an_abort_no_change(
    hass: HomeAssistant, ws: Any
) -> None:
    """An entry the flow's reload leaves unloaded comes back with Core's
    reason; a flow aborted without an answer reports the entry unchanged."""

    async def set_up(hass: HomeAssistant, entry: ConfigEntry) -> None:
        if entry.data["name"] == "bad":
            raise ConfigEntryNotReady("device offline")

    async def unload(hass: HomeAssistant, entry: ConfigEntry) -> None:
        return None

    mock_integration(
        hass, MockModule(_RELOADED, async_setup_entry=set_up, async_unload_entry=unload)
    )
    mock_platform(hass, f"{_RELOADED}.config_flow")
    entry = MockConfigEntry(domain=_RELOADED, data={"name": "old"})
    entry.add_to_hass(hass)
    with mock_config_flow(_RELOADED, _ReloadFlow):
        assert await hass.config_entries.async_setup(entry.entry_id)
        started = await _step(
            ws, action="start", kind="reconfigure", entry_id=entry.entry_id
        )
        aborted = await _step(
            ws, action="abort", kind="reconfigure", flow_id=started["step"]["flow_id"]
        )
        started = await _step(
            ws, action="start", kind="reconfigure", entry_id=entry.entry_id
        )

        failed = await _step(
            ws,
            action="continue",
            kind="reconfigure",
            flow_id=started["step"]["flow_id"],
            user_input={"name": "bad"},
        )
        await hass.async_block_till_done()

    assert aborted["entry"] == {
        "entry_id": entry.entry_id,
        "state": "loaded",
        "updated": False,
    }
    assert failed["entry"] == {
        "entry_id": entry.entry_id,
        "state": "setup_retry",
        "reason": "device offline",
        "updated": True,
    }


async def test_a_reload_still_running_at_the_wait_s_end_is_reported_pending(
    hass: HomeAssistant, ws: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply does not wait for a reload longer than ``RELOAD_WAIT_S``; it
    says the reload is pending instead of naming a state as final."""
    monkeypatch.setattr(flow_step, "RELOAD_WAIT_S", 0.01)
    gate = asyncio.Event()

    async def set_up(hass: HomeAssistant, entry: ConfigEntry) -> None:
        if entry.data["name"] == "slow":
            await gate.wait()

    async def unload(hass: HomeAssistant, entry: ConfigEntry) -> None:
        return None

    mock_integration(
        hass, MockModule(_RELOADED, async_setup_entry=set_up, async_unload_entry=unload)
    )
    mock_platform(hass, f"{_RELOADED}.config_flow")
    entry = MockConfigEntry(domain=_RELOADED, data={"name": "old"})
    entry.add_to_hass(hass)
    with mock_config_flow(_RELOADED, _ReloadFlow):
        assert await hass.config_entries.async_setup(entry.entry_id)
        started = await _step(
            ws, action="start", kind="reconfigure", entry_id=entry.entry_id
        )

        finished = await _step(
            ws,
            action="continue",
            kind="reconfigure",
            flow_id=started["step"]["flow_id"],
            user_input={"name": "slow"},
        )
        gate.set()
        await hass.async_block_till_done()

    assert finished["entry"]["reload_pending"] is True
    assert finished["entry"]["updated"] is True


class _StartsAnotherIntegrationsFlow(_ReloadFlow):
    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            await self.hass.config_entries.flow.async_init(
                "derivative", context={"source": "user"}
            )
        return await super().async_step_reconfigure(user_input)


async def test_a_flow_of_another_integration_is_listed_without_same_target(
    hass: HomeAssistant, ws: Any
) -> None:
    """Core does not say which flow a call handed over to, so a flow that
    names neither the call's integration nor its entry is not marked as its."""
    mock_integration(hass, MockModule(_RELOADED))
    mock_platform(hass, f"{_RELOADED}.config_flow")
    entry = MockConfigEntry(domain=_RELOADED, data={"name": "old"})
    entry.add_to_hass(hass)
    with mock_config_flow(_RELOADED, _StartsAnotherIntegrationsFlow):
        started = await _step(
            ws, action="start", kind="reconfigure", entry_id=entry.entry_id
        )

        finished = await _step(
            ws,
            action="continue",
            kind="reconfigure",
            flow_id=started["step"]["flow_id"],
            user_input={"name": "new"},
        )
        await hass.async_block_till_done()

    (other,) = finished["new_flows"]
    assert (other["handler"], other["same_target"]) == ("derivative", False)
    hass.config_entries.flow.async_abort(other["flow_id"])


class _ScanFlow(ConfigFlow):
    """A progress step whose task ends when the test says so."""

    VERSION = 1
    found = asyncio.Event()
    task: asyncio.Task[Any] | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self.task is None:
            self.task = self.hass.async_create_task(self.found.wait())
        if self.task.done():
            return self.async_show_progress_done(next_step_id="scanned")
        return self.async_show_progress(
            step_id="user", progress_action="scanning", progress_task=self.task
        )

    async def async_step_scanned(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_abort(reason="scanned")


async def test_a_record_read_names_the_flow_and_sends_it_nothing(
    hass: HomeAssistant, ws: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core moves a flow on from a progress step whose task has finished as
    soon as anything is sent to it: the read leaves it there, and the
    continue that follows is what ends it."""
    monkeypatch.setattr(_ScanFlow, "found", asyncio.Event())
    mock_integration(hass, MockModule(_RELOADED))
    mock_platform(hass, f"{_RELOADED}.config_flow")
    with mock_config_flow(_RELOADED, _ScanFlow):
        started = await _step(ws, action="start", kind="config", domain=_RELOADED)
        flow_id = started["step"]["flow_id"]
        _ScanFlow.found.set()
        await hass.async_block_till_done()

        held = await _step(ws, action="record", kind="config", flow_id=flow_id)
        again = await _step(ws, action="record", kind="config", flow_id=flow_id)
        moved = await _step(ws, action="continue", kind="config", flow_id=flow_id)
        gone = await _step(ws, action="record", kind="config", flow_id=flow_id)

    assert held == again == {"supported": True, "ok": True, "flow": started["flow"]}
    assert (moved["step"]["type"], moved["step"]["reason"]) == ("abort", "scanned")
    assert gone == {"supported": True, "ok": True}
