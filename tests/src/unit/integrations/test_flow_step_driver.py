"""The flow step driver (``integration_flow_steps``) on a real ``hass``.

With the component, every step comes from Core's own flow tools through
``ha_mcp_tools/flow_step``; without it, from Core's REST flow endpoints.
Tests that hold on both routes take ``flow_client``, which runs them once on
each. Every flow, step and refusal below is Core's.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import probatio
import pytest
from homeassistant import data_entry_flow
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, mock_config_flow
from pytest_homeassistant.typing import ClientSessionGenerator

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantAuthError,
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.config_entry_flow_errors import APPLIED_BUT_UNVERIFIED
from ha_mcp.tools.helpers import exception_to_structured_error
from ha_mcp.tools.integration_flow_steps import (
    FlowTarget,
    abort_flow,
    advance_flow,
    options_target,
    preview_flow,
    reconfigure_target,
    step_response,
    subentry_target,
)

from .._mock_flow_integration import mock_flow_integration, open_flow_ids
from .._tool_errors import error_body

_PROBE = "flow_step_driver_probe"
_TIME_WINDOW = {"hours": 0, "minutes": 0, "seconds": 0}


@pytest.fixture(autouse=True)
async def serving(hass: HomeAssistant) -> AsyncIterator[None]:
    """A ``hass`` serving Core's flow endpoints and its flow tools."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "llm", {})
    yield
    await hass.async_block_till_done()


def _by_name(fields: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in fields}


def _fields(step: dict[str, Any]) -> list[dict[str, Any]]:
    """The form's fields on either route: formatted, or REST's raw schema."""
    fields: list[dict[str, Any]] = step.get("fields") or step["data_schema"]
    return fields


async def _derivative(hass: HomeAssistant, flow_client: HomeAssistantClient) -> str:
    """A derivative helper made through its config flow; its entry_id."""
    hass.states.async_set("sensor.energy", "1", {"unit_of_measurement": "kWh"})
    outcome = await advance_flow(
        flow_client,
        FlowTarget("config", "derivative"),
        config={
            "name": "Rate",
            "source": "sensor.energy",
            "time_window": _TIME_WINDOW,
            "unit_prefix": "k",
        },
    )
    await hass.async_block_till_done()
    assert outcome.entry_id is not None
    return outcome.entry_id


# --- Core's helpers -------------------------------------------------------------


async def test_a_config_flow_answered_to_its_end_reports_the_entry_it_created(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    entry_id = await _derivative(hass, flow_client)

    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None and entry.domain == "derivative"
    assert open_flow_ids(hass) == []


async def test_a_new_flow_without_answers_is_open_at_its_first_step(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    outcome = await advance_flow(flow_client, FlowTarget("config", "derivative"))

    assert outcome.is_open
    assert outcome.flow_id in open_flow_ids(hass)
    assert "source" in _by_name(_fields(outcome.step))


@pytest.mark.parametrize("opened", [False, True], ids=["new_flow", "open_flow"])
async def test_a_menu_choice_and_its_form_are_answered_in_one_call(
    request: pytest.FixtureRequest,
    hass: HomeAssistant,
    flow_client: HomeAssistantClient,
    opened: bool,
) -> None:
    """Group's flow opens on a menu; the choice opens that group type's form,
    for a new flow as for one already open at the menu. Without the
    component an open flow is answered one step per call, as it always was,
    and the call says the component answers both at once."""
    hass.states.async_set("sensor.a", "1")
    target = FlowTarget("config", "group")
    flow_id = (await advance_flow(flow_client, target)).flow_id if opened else None
    if opened and request.node.callspec.params["flow_client"] == "without_component":
        with pytest.raises(ToolError) as refused:
            await advance_flow(
                flow_client,
                target,
                flow_id=flow_id,
                menu_choice="sensor",
                config={"name": "Both", "entities": ["sensor.a"], "type": "max"},
            )
        assert error_body(refused)["error"]["code"] == "COMPONENT_NOT_INSTALLED"
        assert flow_id in {
            flow["flow_id"] for flow in hass.config_entries.flow.async_progress()
        }
        return
    outcome = await advance_flow(
        flow_client,
        target,
        flow_id=flow_id,
        menu_choice="sensor",
        config={"name": "Both", "entities": ["sensor.a"], "type": "max"},
    )

    assert outcome.entry_id is not None
    entry = hass.config_entries.async_get_entry(outcome.entry_id)
    assert entry is not None and entry.options["group_type"] == "sensor"


async def test_answers_left_after_the_flow_ended_are_counted_unsent(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    hass.states.async_set("sensor.energy", "1", {"unit_of_measurement": "kWh"})
    answer = {"name": "Rate", "source": "sensor.energy", "time_window": _TIME_WINDOW}

    outcome = await advance_flow(
        flow_client, FlowTarget("config", "derivative"), config=[answer, {"name": "x"}]
    )

    assert not outcome.is_open
    assert outcome.unsent == 1


async def test_an_options_edit_keeps_the_values_the_answer_leaves_out(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    """Core's options flow drops an optional value a post leaves out; the
    driver posts the values the form shows under the caller's, as the
    dialog does (#2254)."""
    entry_id = await _derivative(hass, flow_client)
    target = await options_target(flow_client, entry_id)

    outcome = await advance_flow(flow_client, target, config={"round": 4})

    assert not outcome.is_open
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    assert entry.options["round"] == 4
    assert entry.options["unit_prefix"] == "k"
    assert entry.options["source"] == "sensor.energy"


async def test_an_options_edit_reports_the_entry_after_cores_reload(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    entry_id = await _derivative(hass, component_core_client)
    target = await options_target(component_core_client, entry_id)

    outcome = await advance_flow(component_core_client, target, config={"round": 4})

    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None
    assert outcome.entry_state == entry.state.value
    assert outcome.entry_updated is True


async def test_a_flow_opened_for_another_target_is_refused_unanswered(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    """A flow_id ends or continues only the flow of the call's target."""
    opened = await advance_flow(flow_client, FlowTarget("config", "derivative"))
    assert opened.flow_id is not None

    with pytest.raises(ToolError) as refused:
        await abort_flow(flow_client, FlowTarget("config", "group"), opened.flow_id)

    assert error_body(refused)["flow_id"] == opened.flow_id
    assert opened.flow_id in open_flow_ids(hass)


async def test_a_refusal_for_a_flow_core_no_longer_holds_names_no_open_flow(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    """A flow ended in Home Assistant itself (its UI, a restart) is gone:
    Core's refusal must not come back with the flow_id and the advice to
    answer or abort it."""
    target = FlowTarget("config", "derivative")
    opened = await advance_flow(flow_client, target)
    assert opened.flow_id is not None
    hass.config_entries.flow.async_abort(opened.flow_id)

    with pytest.raises(ToolError) as refused:
        await abort_flow(flow_client, target, opened.flow_id)

    body = error_body(refused)
    assert body["flow_id"] is None
    assert "nothing to abort" in body["error"]["suggestion"]


async def test_a_start_whose_answer_was_lost_may_have_been_applied(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    target = FlowTarget("config", "derivative")
    await advance_flow(flow_client, target)  # runs the handshake first

    with (
        patch.object(
            flow_client,
            "run_ws_command",
            AsyncMock(side_effect=HomeAssistantConnectionError("reset")),
        ),
        patch.object(
            flow_client,
            "guarded_request",
            AsyncMock(side_effect=HomeAssistantConnectionError("reset")),
        ),
        pytest.raises(ToolError) as lost,
    ):
        await advance_flow(flow_client, target)

    assert error_body(lost)["status"] == APPLIED_BUT_UNVERIFIED


async def test_abort_ends_the_targets_flow(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    target = FlowTarget("config", "derivative")
    opened = await advance_flow(flow_client, target)
    assert opened.flow_id is not None

    result = await abort_flow(flow_client, target, opened.flow_id)

    assert result["aborted"] is True
    assert open_flow_ids(hass) == []


async def test_a_preview_returns_the_first_form_and_leaves_no_flow_open(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    outcome = await preview_flow(
        flow_client, FlowTarget("config", "group"), menu_choice="light"
    )

    assert outcome.flow_id is None
    assert "entities" in _by_name(_fields(outcome.step))
    assert open_flow_ids(hass) == []


async def test_the_later_forms_core_declares_come_with_an_open_form(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Generic thermostat's flow declares a presets form after its first."""
    target = FlowTarget("config", "generic_thermostat")
    outcome = await advance_flow(component_core_client, target)

    response = await step_response(component_core_client, target, outcome)

    assert response["flow_id"] == outcome.flow_id
    assert [form["step_id"] for form in response["later_forms"]] == ["presets"]


async def test_core_s_refusal_of_a_call_is_its_error_text(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core's flow tool refuses a menu choice sent to a form."""
    target = FlowTarget("config", "derivative")
    opened = await advance_flow(component_core_client, target)

    with pytest.raises(ToolError) as refused:
        await advance_flow(
            component_core_client, target, flow_id=opened.flow_id, menu_choice="sensor"
        )

    body = error_body(refused)
    assert body["error"]["message"] == body["core_error"]["error"]
    assert body["flow_id"] == opened.flow_id
    assert opened.flow_id in open_flow_ids(hass)


async def test_a_refusal_names_this_tools_arguments_for_cores(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core's refusals name its own next_step_id and user_input."""
    target = FlowTarget("config", "derivative")
    opened = await advance_flow(component_core_client, target)

    with pytest.raises(ToolError) as refused:
        await advance_flow(
            component_core_client, target, flow_id=opened.flow_id, menu_choice="sensor"
        )

    suggestions = error_body(refused)["error"]["suggestions"]
    assert any("next_step_id" in s and "menu_choice" in s for s in suggestions)
    assert any("user_input" in s and "config" in s for s in suggestions)


async def test_an_argument_cores_tool_raised_on_is_refused_with_its_text(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core's flow tool raises on an empty menu choice; the message is the
    exception's text, not its class."""
    target = FlowTarget("config", "group")
    opened = await advance_flow(component_core_client, target)

    with pytest.raises(ToolError) as refused:
        await advance_flow(
            component_core_client, target, flow_id=opened.flow_id, menu_choice=""
        )

    body = error_body(refused)
    assert body["error"]["message"] == body["core_error"]["error_text"]


# The refused reconnect's heartbeat timer.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_token_refused_as_the_flow_starts_is_an_auth_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A refused token is not reported as a lost reply that may have
    applied."""
    target = FlowTarget("config", "derivative")
    opened = await advance_flow(component_core_client, target)
    assert opened.flow_id is not None
    await abort_flow(component_core_client, target, opened.flow_id)
    refresh = hass.auth.async_validate_access_token(component_core_client.token)
    assert refresh is not None
    hass.auth.async_remove_refresh_token(refresh)
    # Core closes the revoked token's socket; this command meets the close.
    with contextlib.suppress(HomeAssistantConnectionError):
        await component_core_client.run_ws_command({"type": "ping"})

    with pytest.raises(
        (HomeAssistantAuthError, HomeAssistantConnectionError)
    ) as refused:
        await advance_flow(component_core_client, target)

    error = exception_to_structured_error(refused.value, raise_error=False)
    assert error["error"]["code"] == "AUTH_INVALID_TOKEN"


# --- without the component -----------------------------------------------------


async def test_without_the_component_the_step_is_cores_rest_step_with_a_warning(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_client: ClientSessionGenerator,
) -> None:
    outcome = await advance_flow(core_client, FlowTarget("config", "derivative"))

    http = await hass_client()
    served = await http.get(f"/api/config/config_entries/flow/{outcome.flow_id}")
    assert outcome.step == await served.json()
    assert any(COMPONENT_INSTALL_HINT in warning for warning in outcome.warnings)


async def test_without_the_component_a_refused_answer_leads_with_cores_field_errors(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's REST answers an invalid answer with only its field errors."""
    hass.states.async_set("sensor.energy", "1", {"unit_of_measurement": "kWh"})
    answer = {"name": "Rate", "source": "sensor.energy", "time_window": _TIME_WINDOW}

    with pytest.raises(ToolError) as refused:
        await advance_flow(
            core_client,
            FlowTarget("config", "derivative"),
            config={**answer, "round": "many"},
        )

    body = error_body(refused)
    errors = body["core_error"]["response_body"]["errors"]
    assert errors
    assert all(str(text) in body["error"]["message"] for text in errors.values())


async def test_without_the_component_core_s_rest_refusal_is_its_text(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_client: ClientSessionGenerator,
) -> None:
    with pytest.raises(ToolError) as refused:
        await advance_flow(core_client, FlowTarget("config", "not_an_integration"))

    body = error_body(refused)
    assert body["error"]["message"] == body["core_error"]["response_body"]["message"]


async def test_without_the_component_an_ended_entry_flow_says_its_state_is_unread(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    entry_id = await _derivative(hass, core_client)
    target = await options_target(core_client, entry_id)

    outcome = await advance_flow(core_client, target, config={"round": 4})

    assert outcome.entry_state is None
    assert any("only through the ha_mcp_tools" in w for w in outcome.warnings)


async def test_without_the_component_a_flow_core_lists_in_progress_is_bound(
    hass: HomeAssistant, core_client: HomeAssistantClient, probe: None
) -> None:
    """A flow no user started (here a discovery) is bound from Core's
    in-progress row, though this server did not open it."""
    started = await hass.config_entries.flow.async_init(
        _PROBE, context={"source": "zeroconf"}
    )

    outcome = await advance_flow(
        core_client, FlowTarget("config", _PROBE), flow_id=started["flow_id"]
    )

    assert outcome.flow_id == started["flow_id"]


# --- a flow's outcomes -----------------------------------------------------------


class _ProbeRun:
    release: asyncio.Event | None = None


async def _released(release: asyncio.Event) -> None:
    await release.wait()


def _form(flow: Any, step_id: str, stored: Mapping[str, Any], **kwargs: Any) -> Any:
    schema = probatio.Schema(
        {
            probatio.Optional("host"): selector.TextSelector(),
            probatio.Optional("api_key"): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        }
    )
    return flow.async_show_form(
        step_id=step_id,
        data_schema=flow.add_suggested_values_to_schema(schema, stored),
        **kwargs,
    )


async def _answered(
    flow: Any, step_id: str, stored: Mapping[str, Any], user_input: Any
) -> Any:
    """A form that refuses host ``refuse`` and aborts on host ``abort``."""
    if user_input is not None:
        if user_input.get("host") == "refuse":
            return _form(flow, step_id, stored, errors={"host": "invalid"})
        if user_input.get("host") == "abort":
            return flow.async_abort(reason="gone")
        if user_input.get("host") == "scan":
            return await flow.async_step_scan()
        if user_input.get("host") == "login":
            return flow.async_external_step(step_id="login", url="https://x.example")
        if user_input.get("host") == "crash":
            raise ValueError("integration bug")
        if user_input.get("host") == "spawn":
            await flow.hass.config_entries.flow.async_init(
                _PROBE, context={"source": "zeroconf"}
            )
    return _form(flow, step_id, stored)


class _PlaneFlow(ConfigSubentryFlow):
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="Plane", data=user_input)
        return _form(self, "user", {})


class _ProbeFlow(ConfigFlow):
    VERSION = 1
    task: asyncio.Task[None] | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        return await _answered(self, "user", {}, user_input)

    async def async_step_zeroconf(self, discovery_info: Any) -> ConfigFlowResult:
        return _form(self, "user", {})

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        stored = self._get_reconfigure_entry().data
        return await _answered(self, "reconfigure", stored, user_input)

    async def async_step_scan(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        release = _ProbeRun.release
        assert release is not None
        if self.task is None:
            self.task = self.hass.async_create_task(_released(release))
        if self.task.done():
            return self.async_show_progress_done(next_step_id="scanned")
        return self.async_show_progress(
            step_id="scan", progress_action="scanning", progress_task=self.task
        )

    async def async_step_scanned(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_abort(reason="scanned")

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {"plane": _PlaneFlow}


@pytest.fixture
def probe(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    release = asyncio.Event()
    monkeypatch.setattr(_ProbeRun, "release", release)
    mock_flow_integration(hass, _PROBE, tmp_path, monkeypatch)
    with mock_config_flow(_PROBE, _ProbeFlow):
        yield
    release.set()


@pytest.fixture
def entry(hass: HomeAssistant, probe: None) -> MockConfigEntry:
    config_entry = MockConfigEntry(
        domain=_PROBE, data={"host": "10.0.0.1", "api_key": "sk-LIVE"}
    )
    config_entry.add_to_hass(hass)
    return config_entry


@pytest.mark.parametrize("in_section", [False, True], ids=["field", "in_section"])
async def test_an_answer_core_drops_because_its_field_is_hidden_is_named(
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    probe: None,
    monkeypatch: pytest.MonkeyPatch,
    in_section: bool,
) -> None:
    """Core stores the other answers and says nothing: history_stats given a
    start and an end without ``period: custom`` counts today instead."""

    async def step_user(flow: ConfigFlow, user_input: Any = None) -> ConfigFlowResult:
        if user_input is not None:
            return flow.async_create_entry(title="Probe", data=user_input)
        schema = probatio.Schema(
            {
                probatio.Required("period"): selector.TextSelector(),
                data_entry_flow.Optional(
                    "start", visible={"field": "period", "value": "custom"}
                ): selector.TextSelector(),
            }
        )
        if in_section:
            window = data_entry_flow.section(schema)
            schema = probatio.Schema({probatio.Required("window"): window})
        return flow.async_show_form(step_id="user", data_schema=schema)

    monkeypatch.setattr(_ProbeFlow, "async_step_user", step_user)

    def placed(answers: dict[str, str]) -> dict[str, Any]:
        return {"window": answers} if in_section else answers

    outcomes = [
        await advance_flow(
            flow_step_client,
            FlowTarget("config", _PROBE),
            config=placed({"period": period, "start": "00:00"}),
        )
        for period in ("today", "custom")
    ]

    stored = [dict(e.data) for e in hass.config_entries.async_entries(_PROBE)]
    assert stored == [
        placed({"period": "today"}),
        placed({"period": "custom", "start": "00:00"}),
    ]
    (warning,) = outcomes[0].warnings
    assert ("window.start" if in_section else "start") in warning
    assert '"value": "custom"' in warning
    assert outcomes[1].warnings == []


def _period_form(flow: Any, step_id: str, **kwargs: Any) -> Any:
    """``start`` shows only for ``period: custom``; both show a stored value."""
    start = data_entry_flow.Optional(
        "start", visible={"field": "period", "value": "custom"}
    )
    schema = probatio.Schema({probatio.Required("period"): str, start: str})
    shown = {"period": "today", "start": "00:00"}
    return flow.async_show_form(
        step_id=step_id,
        data_schema=flow.add_suggested_values_to_schema(schema, shown),
        **kwargs,
    )


async def test_a_hidden_value_the_caller_did_not_send_gives_no_warning(
    flow_step_client: HomeAssistantClient,
    entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The form's own stored value goes along with an edit, as in the dialog."""
    stored: list[Any] = []

    async def step(flow: ConfigFlow, user_input: Any = None) -> ConfigFlowResult:
        if user_input is None:
            return _period_form(flow, "reconfigure")
        stored.append(user_input)
        return flow.async_abort(reason="saved")

    monkeypatch.setattr(_ProbeFlow, "async_step_reconfigure", step)
    target = await reconfigure_target(flow_step_client, entry.entry_id)

    outcome = await advance_flow(flow_step_client, target, config={"period": "today"})

    assert stored == [{"period": "today"}]
    assert outcome.warnings == []


@pytest.mark.parametrize(
    ("applied", "invalid"),
    [(1, {}), (0, {}), (0, {"bogus": 1})],
    ids=["answer_before", "refused_by_the_step", "refused_by_the_form"],
)
async def test_a_refusal_names_what_core_left_out_of_the_answers(
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    probe: None,
    monkeypatch: pytest.MonkeyPatch,
    applied: int,
    invalid: dict[str, Any],
) -> None:
    """The caller goes on from the refused step, so it would never hear that
    Core dropped a part of the answer before it; what was dropped from the
    refused one can be why it was refused."""

    async def step_user(flow: ConfigFlow, user_input: Any = None) -> ConfigFlowResult:
        if user_input is not None and applied:
            return _form(flow, "reconfigure", {})
        errors = {"base": "invalid"} if user_input is not None else {}
        return _period_form(flow, "user", errors=errors)

    async def step_second(flow: ConfigFlow, user_input: Any) -> ConfigFlowResult:
        return _form(flow, "reconfigure", {}, errors={"host": "invalid"})

    monkeypatch.setattr(_ProbeFlow, "async_step_user", step_user)
    monkeypatch.setattr(_ProbeFlow, "async_step_reconfigure", step_second)

    answers = [{"period": "today", "start": "00:00", **invalid}, {"host": "refuse"}]
    with pytest.raises(ToolError) as refused:
        await advance_flow(
            flow_step_client,
            FlowTarget("config", _PROBE),
            config=answers[: applied + 1],
        )

    body = error_body(refused)
    assert body.get("answers_applied", 0) == applied
    (warning,) = body["warnings"]
    assert "left out start" in warning


async def test_a_form_returned_with_errors_raises_them_and_stays_open(
    hass: HomeAssistant, flow_client: HomeAssistantClient, probe: None
) -> None:
    with pytest.raises(ToolError) as refused:
        await advance_flow(
            flow_client, FlowTarget("config", _PROBE), config={"host": "refuse"}
        )

    body = error_body(refused)
    assert body["errors"].keys() == {"host"}
    assert body["flow_id"] in open_flow_ids(hass)


async def test_a_config_flow_that_aborts_raises_with_cores_reason(
    hass: HomeAssistant, flow_client: HomeAssistantClient, probe: None
) -> None:
    with pytest.raises(ToolError) as refused:
        await advance_flow(
            flow_client, FlowTarget("config", _PROBE), config={"host": "abort"}
        )

    assert error_body(refused)["reason"] == "gone"
    assert open_flow_ids(hass) == []


async def test_an_abort_after_an_applied_answer_does_not_ask_for_the_rest(
    hass: HomeAssistant, flow_client: HomeAssistantClient, probe: None
) -> None:
    """The flow Core ended takes no more answers: the refusal counts the
    applied one without telling the caller to send the rest with flow_id."""
    with pytest.raises(ToolError) as refused:
        await advance_flow(
            flow_client,
            FlowTarget("config", _PROBE),
            config=[{"host": "first"}, {"host": "abort"}],
        )

    body = error_body(refused)
    assert (body["answers_applied"], body["reason"]) == (1, "gone")
    assert "flow_id" not in body["error"]["suggestion"]
    assert open_flow_ids(hass) == []


async def test_a_flow_core_ended_over_an_answer_is_not_said_to_go_on(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, probe: None
) -> None:
    """Core's flow tool ends a flow whose next step needs a browser and refuses
    the answer."""
    with pytest.raises(ToolError) as refused:
        await advance_flow(
            component_core_client,
            FlowTarget("config", _PROBE),
            config=[{"host": "first"}, {"host": "login"}],
        )

    body = error_body(refused)
    assert open_flow_ids(hass) == []
    assert body["answers_applied"] == 1
    assert "flow_id" not in body["error"]["suggestion"]


async def test_a_reconfigure_flows_abort_is_its_outcome(
    hass: HomeAssistant, flow_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    """Core ends a reconfigure flow with an abort either way; the caller
    reads it."""
    target = await reconfigure_target(flow_client, entry.entry_id)

    outcome = await advance_flow(flow_client, target, config={"host": "abort"})

    assert not outcome.is_open
    assert outcome.step["reason"] == "gone"


async def test_a_progress_step_is_returned_without_waiting(
    hass: HomeAssistant, flow_client: HomeAssistantClient, probe: None
) -> None:
    outcome = await advance_flow(
        flow_client, FlowTarget("config", _PROBE), config={"host": "scan"}
    )

    assert outcome.is_open
    assert outcome.step["step_id"] == "scan"
    assert outcome.step["progress_action"] == "scanning"
    release = _ProbeRun.release
    assert release is not None
    release.set()
    await hass.async_block_till_done()


async def test_a_flow_past_its_progress_task_is_not_moved_on_by_the_target_check(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, probe: None
) -> None:
    """Core leaves a flow whose progress task finished waiting for the next
    call, and any answer moves it on. An abort, and a call for another
    target, must not be that answer."""
    target = FlowTarget("config", _PROBE)
    outcome = await advance_flow(component_core_client, target, config={"host": "scan"})
    assert outcome.flow_id is not None
    release = _ProbeRun.release
    assert release is not None
    release.set()
    await hass.async_block_till_done()

    with pytest.raises(ToolError):
        await abort_flow(
            component_core_client, FlowTarget("config", "group"), outcome.flow_id
        )
    assert open_flow_ids(hass) == [outcome.flow_id]

    await abort_flow(component_core_client, target, outcome.flow_id)
    assert open_flow_ids(hass) == []


async def test_a_refusal_after_earlier_answers_says_how_many_were_applied(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    """A caller resending the whole list would answer the refused step with
    its first answer, so the refusal names the answers already applied."""
    hass.states.async_set("sensor.raw", "1")

    with pytest.raises(ToolError) as refused:
        await advance_flow(
            flow_client,
            FlowTarget("config", "compensation"),
            config=[{"name": "Comp", "entity_id": "sensor.raw"}, {"bogus": 1}],
        )

    body = error_body(refused)
    assert body["answers_applied"] == 1
    assert "'options'" in body["error"]["suggestion"]
    assert body["flow_id"] in open_flow_ids(hass)


async def test_a_menu_choice_is_not_counted_as_an_applied_answer(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    """A refused first form answer after a menu choice is Core's refusal
    unchanged: no config answer was applied."""
    with pytest.raises(ToolError) as refused:
        await advance_flow(
            flow_client,
            FlowTarget("config", "group"),
            menu_choice="light",
            config=[{"bogus": 1}],
        )

    body = error_body(refused)
    assert "answers_applied" not in body
    assert body["flow_id"] in open_flow_ids(hass)


async def test_a_step_that_raises_inside_home_assistant_points_at_its_log(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, probe: None
) -> None:
    """An error an integration's step raises is not Core's refusal: the
    failure says where the error is and that the flow may still be open."""
    with pytest.raises(ToolError) as failed:
        await advance_flow(
            component_core_client,
            FlowTarget("config", _PROBE),
            config={"host": "crash"},
        )

    body = error_body(failed)
    assert body["ha_error_code"] == "unknown_error"
    assert "ha_get_logs" in body["error"]["suggestion"]
    assert body["flow_id"] in open_flow_ids(hass)


async def test_a_preview_whose_menu_choice_core_refuses_leaves_no_flow_open(
    hass: HomeAssistant, flow_client: HomeAssistantClient
) -> None:
    with pytest.raises(ToolError):
        await preview_flow(
            flow_client, FlowTarget("config", "template"), menu_choice="nope"
        )

    assert open_flow_ids(hass) == []


async def test_a_preview_returns_cores_abort_without_raising(
    hass: HomeAssistant, flow_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    outcome = await preview_flow(flow_client, FlowTarget("config", _PROBE))

    assert outcome.step["reason"] == "single_instance_allowed"


async def test_a_flow_core_opened_during_the_call_is_reported(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, probe: None
) -> None:
    """Reported after the answers that follow the one that opened it too."""
    outcome = await advance_flow(
        component_core_client,
        FlowTarget("config", _PROBE),
        config=[{"host": "spawn"}, {"host": "again"}],
    )

    opened = [flow["flow_id"] for flow in outcome.new_flows]
    assert outcome.flow_id is not None
    assert opened == [f for f in open_flow_ids(hass) if f != outcome.flow_id]
    assert len(opened) == 1


async def test_a_subentry_create_reports_the_subentry_it_made(
    hass: HomeAssistant, flow_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    target = await subentry_target(flow_client, entry.entry_id, "plane")

    outcome = await advance_flow(flow_client, target, config={"host": "10.0.0.2"})

    assert outcome.subentry_id is not None
    assert entry.subentries[outcome.subentry_id].subentry_type == "plane"


@pytest.mark.usefixtures("redact_on")
async def test_a_forms_stored_password_is_redacted_under_redact_secrets(
    hass: HomeAssistant, flow_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    target = await reconfigure_target(flow_client, entry.entry_id)

    outcome = await advance_flow(flow_client, target)

    assert "sk-LIVE" not in str(outcome.step)
    assert "10.0.0.1" in str(outcome.step)


@pytest.mark.usefixtures("redact_on")
async def test_a_refused_forms_stored_password_is_redacted_in_the_error(
    hass: HomeAssistant, flow_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    target = await reconfigure_target(flow_client, entry.entry_id)

    with pytest.raises(ToolError) as refused:
        await advance_flow(flow_client, target, config={"host": "refuse"})

    assert "sk-LIVE" not in str(refused.value)
    assert error_body(refused)["errors"].keys() == {"host"}
