"""ha_set_integration's modes on real Home Assistant Core (issue #1814).

Enable/disable, add (config flow), update options (options flow) and
reconfigure are mutually exclusive. The tool runs on the server's own client
against a real ``hass``; the flows are a test integration's own, run by Core's
flow managers, and every refusal below comes before Core is asked anything.
Flows run on both routes: Core's own flow tools through the component, and
Core's REST flow endpoints without it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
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

from .._command_faults import registry_lookup_failing
from .._mock_flow_integration import answer_translations, open_flow_ids
from .._tool_errors import rejected_call_body

DOMAIN = "routed_flow"
_OPTIONS = vol.Schema(
    {vol.Optional("scan_interval"): int, vol.Optional("name_prefix"): str}
)


class _Options(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                _OPTIONS, self.config_entry.options
            ),
        )


class _Flow(ConfigFlow):
    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title=user_input["name"], data=user_input)
        return self.async_show_form(
            step_id="user", data_schema=vol.Schema({vol.Required("name"): str})
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            return self.async_update_reload_and_abort(entry, data_updates=user_input)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required("host"): str}), entry.data
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return _Options()


@pytest.fixture
async def integration(hass: HomeAssistant) -> AsyncIterator[None]:
    """An integration with a setup, an options and a reconfigure flow, whose
    entries set up and unload; Core serves its config API and (``llm``) its
    own flow tools."""
    for domain in ("config", "llm"):
        assert await async_setup_component(hass, domain, {})
    mock_integration(
        hass,
        MockModule(
            DOMAIN,
            async_setup_entry=AsyncMock(return_value=None),
            async_unload_entry=AsyncMock(return_value=None),
        ),
    )
    mock_platform(hass, f"{DOMAIN}.config_flow")
    answer_translations(hass)
    with mock_config_flow(DOMAIN, _Flow):
        yield


@pytest.fixture
def tools(core_client: HomeAssistantClient, integration: None) -> IntegrationTools:
    """The tool without the component."""
    return IntegrationTools(core_client)


@pytest.fixture
def both_tools(flow_client: HomeAssistantClient, integration: None) -> IntegrationTools:
    """The tool with the component and without it."""
    return IntegrationTools(flow_client)


@pytest.fixture
def component_tools(
    component_core_client: HomeAssistantClient, integration: None
) -> IntegrationTools:
    """The tool with the component."""
    return IntegrationTools(component_core_client)


@pytest.fixture
async def entry(hass: HomeAssistant, integration: None) -> MockConfigEntry:
    """A loaded entry with no device, entity or unique_id (Core's own flow
    tool edits only a loaded entry's options)."""
    added = MockConfigEntry(
        domain=DOMAIN,
        title="Hub",
        data={"host": "192.0.2.1"},
        options={"scan_interval": 10, "name_prefix": "hub"},
    )
    added.add_to_hass(hass)
    assert await hass.config_entries.async_setup(added.entry_id)
    return added


@pytest.fixture
def writes(core_client: HomeAssistantClient) -> Iterator[dict[str, Mock]]:
    """Call-through spies on what would start a change in Core."""
    with (
        patch.object(
            core_client, "start_config_flow", wraps=core_client.start_config_flow
        ) as config_flow,
        patch.object(
            core_client, "start_options_flow", wraps=core_client.start_options_flow
        ) as options_flow,
        patch.object(
            core_client,
            "run_ws_command",
            wraps=core_client.run_ws_command,
        ) as websocket,
        patch.object(
            core_client, "collect_ws_command", wraps=core_client.collect_ws_command
        ) as collected,
    ):
        yield {
            "config": config_flow,
            "options": options_flow,
            "ws": websocket,
            "ws_events": collected,
        }


async def _refused(call: Any, fragment: str) -> dict[str, Any]:
    body = await rejected_call_body(call)
    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert fragment in body["error"]["message"], body["error"]["message"]
    return body


def _assert_nothing_started(hass: HomeAssistant, writes: dict[str, Mock]) -> None:
    for spy in writes.values():
        spy.assert_not_called()
    assert open_flow_ids(hass) == []


# --- arguments that name two modes, or none ----------------------------------------


async def test_entry_id_and_domain_together_are_refused(
    hass: HomeAssistant,
    tools: IntegrationTools,
    entry: MockConfigEntry,
    writes: dict[str, Mock],
) -> None:
    await _refused(
        tools.ha_set_integration(entry_id=entry.entry_id, domain=DOMAIN), "not both"
    )
    _assert_nothing_started(hass, writes)


@pytest.mark.parametrize(
    "call",
    [{"domain": DOMAIN}, {"config": {"scan_interval": 30}}],
    ids=["with_domain", "with_config"],
)
async def test_enabled_beside_another_mode_is_refused(
    hass: HomeAssistant,
    tools: IntegrationTools,
    entry: MockConfigEntry,
    writes: dict[str, Mock],
    call: dict[str, Any],
) -> None:
    entry_id = None if "domain" in call else entry.entry_id

    await _refused(
        tools.ha_set_integration(entry_id=entry_id, enabled=True, **call),
        "mutually exclusive",
    )
    _assert_nothing_started(hass, writes)
    assert entry.disabled_by is None


@pytest.mark.parametrize(
    "call",
    [{}, {"flow_id": "open"}, {"flow_id": "open", "config": {"name": "x"}}],
    ids=["nothing", "flow_id_alone", "flow_id_and_answer"],
)
async def test_a_call_naming_no_target_is_told_to_name_it(
    tools: IntegrationTools, call: dict[str, Any]
) -> None:
    """A flow_id continues only its target's flow, so it does not stand alone."""
    await _refused(
        tools.ha_set_integration(**call),
        "A flow_id goes with the domain or entry_id its flow was opened for",
    )


async def test_set_integration_has_explicit_safety_annotations(
    tools: IntegrationTools,
) -> None:
    """Clients ask before a destructive, non-idempotent call."""
    annotations = tools.ha_set_integration.__fastmcp__.annotations
    assert annotations.open_world_hint is False
    assert annotations.destructive_hint is True
    assert annotations.read_only_hint is False
    assert annotations.idempotent_hint is False


# --- each mode reaches its own flow ------------------------------------------------


async def test_a_domain_with_config_adds_the_integration_in_one_call(
    hass: HomeAssistant, both_tools: IntegrationTools, entry: MockConfigEntry
) -> None:
    result = await both_tools.ha_set_integration(
        domain=DOMAIN, config={"name": "Office"}
    )

    created = hass.config_entries.async_get_entry(result["entry_id"])
    assert created is not None
    assert (created.title, result["step"]["type"]) == ("Office", "create_entry")


async def test_a_setup_runs_step_by_step_on_the_flow_id_it_returns(
    hass: HomeAssistant, both_tools: IntegrationTools, entry: MockConfigEntry
) -> None:
    opened = await both_tools.ha_set_integration(domain=DOMAIN)
    assert opened["step"]["step_id"] == "user"
    assert [f["flow_id"] for f in hass.config_entries.flow.async_progress()] == [
        opened["flow_id"]
    ]

    result = await both_tools.ha_set_integration(
        domain=DOMAIN, flow_id=opened["flow_id"], config={"name": "Office"}
    )

    created = hass.config_entries.async_get_entry(result["entry_id"])
    assert created is not None
    assert created.title == "Office"
    assert hass.config_entries.flow.async_progress() == []


async def test_an_entry_id_alone_opens_its_options_form(
    hass: HomeAssistant, both_tools: IntegrationTools, entry: MockConfigEntry
) -> None:
    result = await both_tools.ha_set_integration(entry_id=entry.entry_id)

    assert [f["flow_id"] for f in hass.config_entries.options.async_progress()] == [
        result["flow_id"]
    ]
    assert dict(entry.options) == {"scan_interval": 10, "name_prefix": "hub"}


async def test_an_options_edit_of_one_field_keeps_the_others(
    both_tools: IntegrationTools, entry: MockConfigEntry
) -> None:
    """Core stores what the answer carries, so the fields the caller leaves
    out go back as the form shows them."""
    await both_tools.ha_set_integration(
        entry_id=entry.entry_id, config={"scan_interval": 30}
    )

    assert dict(entry.options) == {"scan_interval": 30, "name_prefix": "hub"}


@pytest.mark.parametrize("reconfigure", [False, True], ids=["options", "reconfigure"])
async def test_abort_ends_the_flow_the_tool_opened(
    hass: HomeAssistant,
    both_tools: IntegrationTools,
    entry: MockConfigEntry,
    reconfigure: bool,
) -> None:
    opened = await both_tools.ha_set_integration(
        entry_id=entry.entry_id, reconfigure=reconfigure
    )
    assert open_flow_ids(hass) == [opened["flow_id"]]

    await both_tools.ha_set_integration(
        entry_id=entry.entry_id,
        reconfigure=reconfigure,
        flow_id=opened["flow_id"],
        abort=True,
    )

    assert open_flow_ids(hass) == []


async def test_reconfigure_opens_the_reconfigure_form_of_an_entry_without_identity(
    hass: HomeAssistant, both_tools: IntegrationTools, entry: MockConfigEntry
) -> None:
    """An entry with no device, entity or unique_id is reconfigured by its
    entry_id alone, as Core's own flow tool does."""
    result = await both_tools.ha_set_integration(
        entry_id=entry.entry_id, reconfigure=True
    )

    flows = hass.config_entries.flow.async_progress()
    assert [(f["flow_id"], f["context"]["source"]) for f in flows] == [
        (result["flow_id"], SOURCE_RECONFIGURE)
    ]
    assert hass.config_entries.options.async_progress() == []


@pytest.mark.parametrize(
    ("host", "updated"), [("192.0.2.9", True), ("192.0.2.1", False)]
)
async def test_a_finished_reconfigure_reports_the_entrys_state_and_whether_it_changed(
    hass: HomeAssistant,
    component_tools: IntegrationTools,
    entry: MockConfigEntry,
    host: str,
    updated: bool,
) -> None:
    """Core reloads the entry after the commit; a resubmit of the stored
    values changes nothing. The component reads the entry in process."""
    opened = await component_tools.ha_set_integration(
        entry_id=entry.entry_id, reconfigure=True
    )

    result = await component_tools.ha_set_integration(
        entry_id=entry.entry_id,
        reconfigure=True,
        flow_id=opened["flow_id"],
        config={"host": host},
    )

    assert result["step"]["type"] == "abort"
    assert result["entry_updated"] is updated
    assert result["entry_state"] == ConfigEntryState.LOADED.value
    assert entry.data["host"] == host
    assert hass.config_entries.flow.async_progress() == []


# --- enable / disable ------------------------------------------------------------


async def test_disabling_an_entry_marks_it_disabled_by_the_user(
    hass: HomeAssistant, tools: IntegrationTools, entry: MockConfigEntry
) -> None:
    """Core unloads the loaded entry, so no restart is needed."""

    result = await tools.ha_set_integration(entry_id=entry.entry_id, enabled=False)

    assert result["success"] is True
    assert result["entry_id"] == entry.entry_id
    assert result["require_restart"] is False
    assert entry.disabled_by is ConfigEntryDisabler.USER


async def test_a_refused_disable_keeps_cores_answer(
    hass: HomeAssistant, tools: IntegrationTools, entry: MockConfigEntry
) -> None:
    with registry_lookup_failing(hass, "config_entries/disable"):
        error = await rejected_call_body(
            tools.ha_set_integration(entry_id=entry.entry_id, enabled=False)
        )

    assert error["error"]["message"].endswith(": registry unavailable")
    assert error["ha_error_code"] == "home_assistant_error"


async def test_enabling_an_entry_clears_its_disabled_by(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    disabled = MockConfigEntry(domain=DOMAIN, disabled_by=ConfigEntryDisabler.USER)
    disabled.add_to_hass(hass)

    result = await tools.ha_set_integration(entry_id=disabled.entry_id, enabled=True)

    assert result["success"] is True
    assert disabled.disabled_by is None
