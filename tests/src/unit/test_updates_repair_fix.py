"""A Repairs issue's fix flow, one step per ha_manage_updates(action='fix_repair') call.

Every flow is the test integration's own (``_repair_flows_core``), run by
Core's ``RepairsFlowManager``. ``flow_client`` runs each test with the
component, where Core's own fix-flow tools answer, and without it, where Core's
fix-flow REST endpoints do.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from ha_mcp.tools.tools_updates import UpdateTools

from ._command_faults import registry_lookup_failing
from ._held_command import held_command
from ._repair_flows_core import (
    ABORT,
    CODE,
    CONFIRM,
    DOMAIN,
    FORM,
    HANDOFF,
    HANDOFF_ABORT,
    MENU,
    PROGRESS,
    UNFIXABLE,
    issue_exists,
    open_fix_flows,
    raise_issue,
)
from ._repair_flows_core import fix_tools as fix_tools
from ._tool_errors import rejected_call_body
from ._tools_addons_core import outwait, timers

WITH_COMPONENT = pytest.mark.parametrize(
    "flow_client", ["with_component"], indirect=True
)


def _item(issue_id: str, domain: str = DOMAIN) -> list[dict[str, Any]]:
    return [{"domain": domain, "issue_id": issue_id}]


async def _fix(tools: UpdateTools, issue_id: str, **call: Any) -> dict[str, Any]:
    return await tools.ha_manage_updates(
        action="fix_repair", repairs=_item(issue_id), **call
    )


async def test_the_first_call_returns_cores_step_and_its_answer_fixes_the_issue(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    """Core deletes the issue once the flow ends in create_entry."""
    opened = await _fix(fix_tools, CONFIRM)

    assert (opened["step"]["type"], opened["step"]["step_id"]) == ("form", "confirm")
    assert list(open_fix_flows(hass)) == [opened["flow_id"]]

    fixed = await _fix(fix_tools, CONFIRM, flow_id=opened["flow_id"], config={})

    assert fixed["fixed"] is True
    assert fixed["step"]["type"] == "create_entry"
    assert not issue_exists(hass, CONFIRM)
    assert open_fix_flows(hass) == {}


async def test_a_fix_whose_issue_core_still_holds_is_not_reported_fixed(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    """The integration files the issue again as soon as Core deletes it; what
    Core holds after the flow decides ``fixed``, not the step's type."""

    @callback
    def file_again(event: Event[ir.EventIssueRegistryUpdatedData]) -> None:
        if event.data["action"] == "remove" and event.data["issue_id"] == CONFIRM:
            raise_issue(hass, CONFIRM)

    hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, file_again)
    opened = await _fix(fix_tools, CONFIRM)

    result = await _fix(fix_tools, CONFIRM, flow_id=opened["flow_id"], config={})

    assert result["step"]["type"] == "create_entry"
    assert issue_exists(hass, CONFIRM)
    assert result["fixed"] is False


async def test_a_fix_whose_issue_cannot_be_read_back_says_so(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    """The flow ran; Core refusing the readback leaves ``fixed`` unknown, with
    Core's reason, instead of a guess."""
    opened = await _fix(fix_tools, CONFIRM)

    with registry_lookup_failing(hass, "repairs/get_issue_data"):
        result = await _fix(fix_tools, CONFIRM, flow_id=opened["flow_id"], config={})

    assert result["fixed"] is None
    assert any("registry unavailable" in w for w in result["warnings"])


async def test_a_fix_whose_issue_read_back_gets_no_answer_says_so(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    """The flow ran; a read-back Core never answers leaves ``fixed`` unknown
    with a warning, instead of failing a fix that is done."""
    opened = await _fix(fix_tools, CONFIRM)
    before = timers(hass)

    async with held_command(hass, "repairs/get_issue_data") as reading:
        call = asyncio.create_task(
            _fix(fix_tools, CONFIRM, flow_id=opened["flow_id"], config={})
        )
        await reading.reached_by(call)
        await outwait(hass, 29, 30, before)
        result = await call

    assert result["fixed"] is None
    assert any("could not be read" in w for w in result["warnings"])


@WITH_COMPONENT
async def test_the_step_carries_cores_texts_filled_with_the_issues_placeholders(
    fix_tools: UpdateTools,
) -> None:
    """A fixable issue has no description of its own: the step's title and
    description, which Core fills with the issue's placeholders, tell the
    caller what the fix does, and Core's finish text what it did."""
    opened = await _fix(fix_tools, CONFIRM)
    fixed = await _fix(fix_tools, CONFIRM, flow_id=opened["flow_id"], config={})

    assert opened["step"]["title"] == "Replace the kettle"
    assert opened["step"]["description"] == (
        "Select Submit once the kettle is replaced."
    )
    assert fixed["step"]["description"] == "The kettle works again."


async def test_a_refused_answer_keeps_the_flow_open_and_a_corrected_one_fixes(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    opened = await _fix(fix_tools, FORM)

    body = await rejected_call_body(
        _fix(fix_tools, FORM, flow_id=opened["flow_id"], config={"code": "0000"})
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert list(body["errors"]) == ["code"]
    assert open_fix_flows(hass) == {opened["flow_id"]: "code"}

    fixed = await _fix(
        fix_tools, FORM, flow_id=opened["flow_id"], config={"code": CODE}
    )

    assert fixed["fixed"] is True
    assert not issue_exists(hass, FORM)


async def test_a_menu_choice_answers_the_menu(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    opened = await _fix(fix_tools, MENU)

    assert opened["step"]["type"] == "menu"
    assert "replace" in opened["step"]["menu_options"]

    fixed = await _fix(
        fix_tools, MENU, flow_id=opened["flow_id"], menu_choice="replace"
    )

    assert fixed["fixed"] is True
    assert not issue_exists(hass, MENU)


async def test_an_abort_by_home_assistant_fails_the_call_and_keeps_the_issue(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    body = await rejected_call_body(_fix(fix_tools, ABORT))

    assert body["reason"] == "not_now"
    assert issue_exists(hass, ABORT)
    assert open_fix_flows(hass) == {}


async def test_abort_ends_the_open_fix_flow_and_keeps_the_issue(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    opened = await _fix(fix_tools, CONFIRM)

    ended = await _fix(fix_tools, CONFIRM, flow_id=opened["flow_id"], abort=True)

    assert ended["aborted"] is True
    assert open_fix_flows(hass) == {}
    assert issue_exists(hass, CONFIRM)


@pytest.mark.parametrize(
    ("issue_id", "fixed"), [(HANDOFF, True), (HANDOFF_ABORT, False)]
)
async def test_a_fix_handed_over_to_another_flow_returns_that_flow(
    hass: HomeAssistant, fix_tools: UpdateTools, issue_id: str, fixed: bool
) -> None:
    """Core's next_flow is the fix continuing elsewhere, not a failure; Core
    keeps the issue when the fix flow itself aborted. Without the component
    the step names it as next_flow; with it, Core's record of the flow it
    opened comes as new_flows."""
    result = await _fix(fix_tools, issue_id)

    [setup] = hass.config_entries.flow.async_progress()
    handed = result.get("next_flow") or [
        flow["flow_id"] for flow in result.get("new_flows", [])
    ]
    assert result["fixed"] is fixed
    assert setup["flow_id"] in handed
    assert issue_exists(hass, issue_id) is not fixed


async def test_a_progress_step_is_returned_and_read_again_with_flow_id(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    """The call does not wait on a progress step; once its task is done, a
    call with flow_id alone returns the step that follows."""
    opened = await _fix(fix_tools, PROGRESS)

    assert opened["step"]["type"] == "progress"
    assert opened["flow_id"] in open_fix_flows(hass)

    await hass.async_block_till_done()
    after = await _fix(fix_tools, PROGRESS, flow_id=opened["flow_id"])

    assert after["step"]["step_id"] == "confirm"
    assert open_fix_flows(hass) == {opened["flow_id"]: "confirm"}


@pytest.mark.parametrize("issue_id", [UNFIXABLE, "never_filed"])
async def test_an_issue_without_a_fix_flow_is_refused_by_home_assistant(
    hass: HomeAssistant, fix_tools: UpdateTools, issue_id: str
) -> None:
    """Core refuses to start a fix flow for an issue that is not fixable or
    that it does not hold; nothing opens."""
    await rejected_call_body(_fix(fix_tools, issue_id))

    assert open_fix_flows(hass) == {}


async def test_a_flow_id_given_with_another_issue_is_refused_before_it_is_sent(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    """Core's flow is still at its step and no flow was opened for the other issue."""
    opened = await _fix(fix_tools, CONFIRM)

    body = await rejected_call_body(
        _fix(fix_tools, FORM, flow_id=opened["flow_id"], config={})
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert open_fix_flows(hass) == {opened["flow_id"]: "confirm"}
    assert issue_exists(hass, CONFIRM)


@WITH_COMPONENT
@pytest.mark.parametrize(("issue_id", "continued"), [(CONFIRM, True), (FORM, False)])
async def test_a_flow_home_assistant_opened_continues_only_for_its_issue(
    hass: HomeAssistant, fix_tools: UpdateTools, issue_id: str, continued: bool
) -> None:
    """Core's record of the flow names the issue it was opened for."""
    manager = repairs_flow_manager(hass)
    assert manager is not None
    started = await manager.async_init(DOMAIN, context={"issue_id": CONFIRM})
    call = _fix(fix_tools, issue_id, flow_id=started["flow_id"], config={})

    if continued:
        assert (await call)["fixed"] is True
    else:
        body = await rejected_call_body(call)
        assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
        assert open_fix_flows(hass) == {started["flow_id"]: "confirm"}


async def test_a_fix_flow_of_ha_mcps_own_component_is_refused(
    hass: HomeAssistant, fix_tools: UpdateTools
) -> None:
    """Its fixes restart Home Assistant or replace the server's own token."""
    body = await rejected_call_body(
        fix_tools.ha_manage_updates(
            action="fix_repair",
            repairs=_item("server_token_needed", "ha_mcp_tools"),
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "ha_mcp_tools" in body["error"]["message"]
    assert open_fix_flows(hass) == {}


@pytest.mark.parametrize(
    "repairs", [None, [], _item(CONFIRM) + _item(FORM), [{"domain": DOMAIN}]]
)
async def test_fix_repair_needs_exactly_one_issue(
    hass: HomeAssistant, fix_tools: UpdateTools, repairs: Any
) -> None:
    body = await rejected_call_body(
        fix_tools.ha_manage_updates(action="fix_repair", repairs=repairs)
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert open_fix_flows(hass) == {}
