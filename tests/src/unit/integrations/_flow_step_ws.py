"""Shared pieces of the ``ha_mcp_tools/flow_step`` component tests: the
command on a ``hass`` that serves Core's flow tools, and a probe integration
with a menu, a progress step and subentries. Every flow is Core's own."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import voluptuous as vol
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
from homeassistant.core import HomeAssistant, callback
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import mock_config_flow

from .._component_core import ws_result
from .._mock_flow_integration import mock_flow_integration


@pytest.fixture
async def ws(hass: HomeAssistant, component_ws: Any) -> Any:
    """The component's commands on a ``hass`` that serves Core's flow tools."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "llm", {})
    return component_ws


async def _step(ws: Any, **params: Any) -> dict[str, Any]:
    reply: dict[str, Any] = await ws_result(ws, "ha_mcp_tools/flow_step", **params)
    return reply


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
