"""``ha_mcp_tools/flow_step``: the reply once a flow ends or is refused.

What the reply says of the entry a finished flow belongs to (after the reload
Core runs), of a refused or aborted flow, of the flows that appeared during
the call, and the ``record`` read that sends a flow nothing. Every flow and
refusal is Core's, on a real ``hass``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from custom_components.ha_mcp_tools import flow_step

from ._flow_step_ws import _NAME, _PROBE, _create_derivative, _step
from ._flow_step_ws import probe as probe
from ._flow_step_ws import ws as ws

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
