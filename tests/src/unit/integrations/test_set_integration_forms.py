"""ha_set_integration's setup and options steps without an answer (#2632).

Every flow below is Core's: the server's client drives the config and options
flows of mock integrations on a real ``hass``, through Core's own flow tools
with the component and Core's REST flow endpoints without it. The tool
returns Core's step whatever its type.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import probatio
import pytest
from homeassistant.components import websocket_api
from homeassistant.components.frontend import websocket_get_translations
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._tool_errors import rejected_call_body

_DOMAIN = "flow_forms"
_MENU_DOMAIN = "flow_menu"
_PROGRESS_DOMAIN = "flow_progress"

_STRINGS = {
    _DOMAIN: {
        "config": {"step": {"user": {"data_description": {"host": "Device IP."}}}},
        "options": {"step": {"advanced": {"data": {"host": "Host"}}}},
    },
    _PROGRESS_DOMAIN: {"config": {"progress": {"scanning": "Scanning the network."}}},
}
_HOST = probatio.Schema({probatio.Required("host"): str})
_MENU = ["basic", "advanced"]


class _OptionsMenuFlow(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=_MENU)

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_form(step_id="advanced", data_schema=_HOST)


class _FormsFlow(ConfigFlow):
    """A setup form with more forms after it and an options menu."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_form(step_id="user", data_schema=_HOST, last_step=False)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return _OptionsMenuFlow()


class _MenuFlow(ConfigFlow):
    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=_MENU)

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_form(step_id="advanced", data_schema=_HOST)


class _NoOptionsFlow(ConfigFlow):
    VERSION = 1


@pytest.fixture
def integrations(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """The mock integrations, with their translations, and their flows."""
    # Core reads a mocked integration's translations from its relative
    # package path, so the integration's files live under the test's own cwd.
    monkeypatch.chdir(tmp_path)
    for domain, strings in _STRINGS.items():
        folder = tmp_path / "homeassistant" / "components" / domain / "translations"
        folder.mkdir(parents=True)
        (folder / "en.json").write_text(json.dumps(strings), encoding="utf-8")
    for domain in (_DOMAIN, _MENU_DOMAIN, _PROGRESS_DOMAIN, "flow_bare"):
        mock_integration(
            hass,
            MockModule(domain, async_setup_entry=AsyncMock(return_value=None)),
            top_level_files={"translations"} if domain in _STRINGS else set(),
        )
        mock_platform(hass, f"{domain}.config_flow", None)
    with (
        mock_config_flow(_DOMAIN, _FormsFlow),
        mock_config_flow(_MENU_DOMAIN, _MenuFlow),
        mock_config_flow("flow_bare", _NoOptionsFlow),
    ):
        yield


@pytest.fixture
async def tools(
    hass: HomeAssistant, flow_client: HomeAssistantClient, integrations: None
) -> IntegrationTools:
    """The tools with the component and without it, on a ``hass`` that serves
    the flow endpoints, the strings and (``llm``) Core's own flow tools."""
    for domain in ("config", "llm"):
        assert await async_setup_component(hass, domain, {})
    websocket_api.async_register_command(hass, websocket_get_translations)
    return IntegrationTools(flow_client)


@pytest.fixture
async def entry(hass: HomeAssistant, tools: IntegrationTools) -> MockConfigEntry:
    """A loaded entry: Core's own flow tool edits only a loaded entry's options."""
    entry = MockConfigEntry(domain=_DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry


def _formatted(hass: HomeAssistant) -> bool:
    """Whether Core's own flow tools format the step (the component serves)."""
    return "ha_mcp_tools/flow_step" in hass.data[websocket_api.DOMAIN]


def _field_names(step: dict[str, Any]) -> list[str]:
    fields: list[dict[str, Any]] = step.get("fields") or step["data_schema"]
    return [f["name"] for f in fields]


async def test_set_integration_returns_the_setup_form_and_keeps_the_flow_open(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    resp = await tools.ha_set_integration(domain="Flow_Forms ")

    assert [flow["flow_id"] for flow in hass.config_entries.flow.async_progress()] == [
        resp["flow_id"]
    ]
    assert resp["step"]["step_id"] == "user"
    assert _field_names(resp["step"]) == ["host"]
    assert resp["domain"] == _DOMAIN


@pytest.mark.parametrize(
    ("call", "says"),
    [
        ({"domain": _DOMAIN, "entry_id": "e1"}, "not both"),
        (
            {"entry_id": "e1", "subentry_id": "sub1"},
            "subentry_id applies only with entry_settings",
        ),
    ],
    ids=["domain-and-entry", "subentry-without-settings"],
)
async def test_set_integration_refuses_a_call_naming_no_single_mode(
    hass: HomeAssistant, tools: IntegrationTools, call: dict[str, Any], says: str
) -> None:
    body = await rejected_call_body(tools.ha_set_integration(**call))

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert says in body["error"]["message"]
    assert hass.config_entries.flow.async_progress() == []
    assert hass.config_entries.options.async_progress() == []


async def test_set_integration_answers_an_options_menu_and_stays_at_the_form_behind(
    hass: HomeAssistant, tools: IntegrationTools, entry: MockConfigEntry
) -> None:
    resp = await tools.ha_set_integration(
        entry_id=entry.entry_id, menu_choice="advanced"
    )

    assert [
        flow["flow_id"] for flow in hass.config_entries.options.async_progress()
    ] == [resp["flow_id"]]
    assert resp["step"]["step_id"] == "advanced"
    assert _field_names(resp["step"]) == ["host"]
    assert resp["entry_id"] == entry.entry_id


async def test_set_integration_options_form_refuses_an_ignored_entry(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    ignored = MockConfigEntry(domain=_DOMAIN, source="ignore")
    ignored.add_to_hass(hass)

    body = await rejected_call_body(tools.ha_set_integration(entry_id=ignored.entry_id))

    assert "ignored" in body["error"]["message"]
    assert hass.config_entries.options.async_progress() == []


async def test_set_integration_options_form_fails_when_the_flow_does(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    """An entry whose integration has no options flow: Core refuses to start one."""
    bare = MockConfigEntry(domain="flow_bare")
    bare.add_to_hass(hass)

    await rejected_call_body(tools.ha_set_integration(entry_id=bare.entry_id))


def test_ha_get_integration_takes_no_menu_choice() -> None:
    params = inspect.signature(IntegrationTools.ha_get_integration).parameters
    assert "menu_choice" not in params


async def test_set_integration_of_a_domain_without_a_flow_is_refused_by_core(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    await rejected_call_body(tools.ha_set_integration(domain="no_such_domain"))

    assert hass.config_entries.flow.async_progress() == []


async def test_set_integration_lists_a_setup_menu_then_answers_it(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    listed = await tools.ha_set_integration(domain=_MENU_DOMAIN)

    assert listed["step"]["type"] == "menu"
    assert list(listed["step"]["menu_options"]) == _MENU

    chosen = await tools.ha_set_integration(
        domain=_MENU_DOMAIN, flow_id=listed["flow_id"], menu_choice="advanced"
    )

    assert chosen["flow_id"] == listed["flow_id"]
    assert chosen["step"]["step_id"] == "advanced"
    assert _field_names(chosen["step"]) == ["host"]


async def test_set_integration_of_a_setup_flow_that_aborts_raises_cores_reason(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    MockConfigEntry(domain="sun").add_to_hass(hass)

    body = await rejected_call_body(tools.ha_set_integration(domain="sun"))

    # Core aborts a second entry of a single-entry integration itself; its
    # own flow tool adds Core's text for the reason.
    assert body["reason"] == "single_instance_allowed"
    if _formatted(hass):
        strings = await async_get_translations(hass, "en", "config", ["homeassistant"])
        key = "component.homeassistant.config.abort.single_instance_allowed"
        assert body["description"] == strings[key]


@pytest.fixture
def scanning(integrations: None) -> Iterator[asyncio.Event]:
    """A setup flow that opens on a progress step; the event ends its task."""
    done = asyncio.Event()

    class _ProgressFlow(ConfigFlow):
        VERSION = 1
        task: asyncio.Task[None] | None = None

        async def async_step_user(
            self, user_input: dict[str, Any] | None = None
        ) -> ConfigFlowResult:
            if self.task is None:
                self.task = self.hass.async_create_task(_wait(done))
            return self.async_show_progress(
                step_id="user", progress_action="scanning", progress_task=self.task
            )

    with mock_config_flow(_PROGRESS_DOMAIN, _ProgressFlow):
        yield done


async def _wait(done: asyncio.Event) -> None:
    await done.wait()


@pytest.fixture
async def progress_flow(
    hass: HomeAssistant, scanning: asyncio.Event
) -> AsyncIterator[None]:
    try:
        yield
    finally:
        scanning.set()
        for flow in hass.config_entries.flow.async_progress():
            hass.config_entries.flow.async_abort(flow["flow_id"])
        await hass.async_block_till_done()


async def test_set_integration_returns_a_progress_step_at_once_with_the_flow_open(
    hass: HomeAssistant, tools: IntegrationTools, progress_flow: None
) -> None:
    resp = await tools.ha_set_integration(domain=_PROGRESS_DOMAIN)

    assert resp["step"]["type"] == "progress"
    assert resp["step"]["progress_action"] == "scanning"
    assert [flow["flow_id"] for flow in hass.config_entries.flow.async_progress()] == [
        resp["flow_id"]
    ]
