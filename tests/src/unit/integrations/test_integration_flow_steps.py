"""One flow step per ``ha_set_integration`` call.

Every flow below is a test integration's own, run by Core's flow managers; the
server's client drives them through Core's own flow tools with the component
and over Core's REST flow endpoints without it (``flow_client``). What the
driver itself does with a step (its refusals, its record checks, a progress
step, an abort): test_flow_step_driver.py; this file covers what
``ha_set_integration`` makes of it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components import websocket_api
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp import config
from ha_mcp.redaction import REDACTED_SET
from ha_mcp.tools.integration_flow_steps import unsent_answers_warning
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._backup_core import backup_settings as backup_settings
from .._mock_flow_integration import loaded, open_flow_ids
from .._tool_errors import rejected_call_body
from ._integration_flow_steps_core import (
    FOLLOWUP,
    REFUSED_ADDRESS,
    SINGLE,
    STEPS,
    config_flow_ids,
    reauth_issue,
    snapshot_count,
    start_reauth,
)
from ._integration_flow_steps_core import annex as annex
from ._integration_flow_steps_core import flow_tools as flow_tools
from ._integration_flow_steps_core import hub as hub


def _formatted(hass: HomeAssistant) -> bool:
    """Whether Core's own flow tools run the flow (the component serves)."""
    return "ha_mcp_tools/flow_step" in hass.data[websocket_api.DOMAIN]


# --- a new flow -------------------------------------------------------------


async def test_answers_left_when_the_flow_ends_come_back_as_a_warning(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    """Each object goes to the form the flow is then at; the ones Home
    Assistant never asked for are named, not silently dropped."""
    answers = [
        {"connection_type": "routing"},
        {"individual_address": "0.0.240"},
        {"x": 1},
    ]

    result = await flow_tools.ha_set_integration(domain=STEPS, config=answers)

    (entry,) = hass.config_entries.async_entries(STEPS)
    assert result["entry_id"] == entry.entry_id
    assert unsent_answers_warning(1) in result["warnings"]


async def test_a_form_shown_first_with_advisory_errors_is_an_open_step(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    """KNX's routing form opens with no_router_discovered after
    connection_type: a new step with errors, not a refused answer."""
    result = await flow_tools.ha_set_integration(
        domain=STEPS, config={"connection_type": "routing"}
    )

    assert result["step"]["step_id"] == "routing"
    assert "base" in result["step"]["errors"]
    assert config_flow_ids(hass) == [result["flow_id"]]


async def test_a_refused_answer_keeps_the_flow_open_to_correct_it(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    opened = await flow_tools.ha_set_integration(
        domain=STEPS, config={"connection_type": "routing"}
    )

    await rejected_call_body(
        flow_tools.ha_set_integration(
            domain=STEPS,
            flow_id=opened["flow_id"],
            config={"individual_address": REFUSED_ADDRESS},
        )
    )

    assert config_flow_ids(hass) == [opened["flow_id"]]


async def test_a_key_the_form_does_not_declare_is_left_to_core_to_refuse(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    """Core's schema decides what a form takes: the key is sent, Core refuses
    it, and the flow stays open."""
    refused = await rejected_call_body(
        flow_tools.ha_set_integration(domain=SINGLE, config={"host": "h", "port": 1})
    )

    assert "port" in json.dumps(refused["core_error"]), refused
    assert len(config_flow_ids(hass)) == 1
    assert hass.config_entries.async_entries(SINGLE) == []


async def test_a_setup_form_gets_only_the_values_the_caller_gave(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    """A setup form's suggested value is a hint, not something to submit."""
    await flow_tools.ha_set_integration(domain=SINGLE, config={"host": "h"})

    (entry,) = hass.config_entries.async_entries(SINGLE)
    assert dict(entry.data) == {"host": "h"}


async def test_a_redaction_placeholder_in_config_is_refused_before_a_flow_opens(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    body = await rejected_call_body(
        flow_tools.ha_set_integration(domain=SINGLE, config={"host": REDACTED_SET})
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert config_flow_ids(hass) == []


async def test_a_setup_that_opens_a_follow_up_flow_names_it_in_new_flows(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    """Core lets a finished setup open the flow its dialog goes on to
    (satel_integra its options flow, scrape its subentry flow), and its
    formatter drops next_flow: the answer names the flow, so it is not left
    open where the caller cannot see it. Without the component Core's raw step
    keeps next_flow."""
    created = await flow_tools.ha_set_integration(domain=FOLLOWUP)

    (entry,) = hass.config_entries.async_entries(FOLLOWUP)
    (options_flow,) = hass.config_entries.options.async_progress()
    assert created["entry_id"] == entry.entry_id
    if _formatted(hass):
        assert [f["flow_id"] for f in created["new_flows"]] == [options_flow["flow_id"]]
        assert "new_flows" in created["message"]
    else:
        assert created["step"]["next_flow"][1] == options_flow["flow_id"]


# --- a flow_id continues the open flow ---------------------------------------


async def test_flow_id_alone_returns_the_step_again_without_answering_it(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    opened = await flow_tools.ha_set_integration(domain=SINGLE)

    again = await flow_tools.ha_set_integration(
        domain=SINGLE, flow_id=opened["flow_id"]
    )

    assert (again["flow_id"], again["step"]["step_id"]) == (opened["flow_id"], "user")
    assert config_flow_ids(hass) == [opened["flow_id"]]
    assert hass.config_entries.async_entries(SINGLE) == []


async def test_a_reconfigure_flow_is_not_continued_as_the_entrys_options_flow(
    hass: HomeAssistant, flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    """reconfigure=True picks the flow a flow_id continues: without it the
    entry_id names the options flow, which this flow is not."""
    opened = await flow_tools.ha_set_integration(
        entry_id=hub.entry_id, reconfigure=True
    )

    await rejected_call_body(
        flow_tools.ha_set_integration(
            entry_id=hub.entry_id, flow_id=opened["flow_id"], config={"host": "h"}
        )
    )

    assert config_flow_ids(hass) == [opened["flow_id"]]
    assert hub.data == {}


async def test_abort_without_flow_id_is_refused_and_opens_nothing(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    body = await rejected_call_body(
        flow_tools.ha_set_integration(domain=SINGLE, abort=True)
    )

    assert "flow_id" in body["error"]["message"]
    assert config_flow_ids(hass) == []


# --- the reauth flow a Repairs issue names --------------------------------------


async def test_the_reauth_flow_a_repairs_issue_names_is_answered_with_the_entry_id(
    hass: HomeAssistant, flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    """Core opens the reauth flow itself when an entry's credentials fail; the
    flow_id its Repairs issue carries continues it with the entry's entry_id,
    and the flow ending in reauth_successful is returned as its end."""
    flow_id = await start_reauth(hass, hub)

    form = await flow_tools.ha_set_integration(entry_id=hub.entry_id, flow_id=flow_id)
    done = await flow_tools.ha_set_integration(
        entry_id=hub.entry_id, flow_id=flow_id, config={"host": "new"}
    )

    assert (form["step"]["type"], form["step"]["step_id"]) == (
        "form",
        "reauth_confirm",
    )
    assert (done["entry_id"], done["step"]["reason"]) == (
        hub.entry_id,
        "reauth_successful",
    )
    if _formatted(hass):
        assert done["entry_updated"] is True
    assert dict(hub.data) == {"host": "new"}
    assert (
        ir.async_get(hass).async_get_issue(HOMEASSISTANT_DOMAIN, reauth_issue(hub))
        is None
    )
    assert open_flow_ids(hass) == []


async def test_a_reauth_flow_is_refused_for_another_entry(
    hass: HomeAssistant,
    flow_tools: IntegrationTools,
    hub: MockConfigEntry,
    annex: MockConfigEntry,
) -> None:
    """Core's record names the entry, so the flow does not carry over to
    another one."""
    flow_id = await start_reauth(hass, hub)

    await rejected_call_body(
        flow_tools.ha_set_integration(
            entry_id=annex.entry_id, flow_id=flow_id, config={"host": "new"}
        )
    )

    assert config_flow_ids(hass) == [flow_id]
    assert dict(hub.data) == {}


async def test_abort_ends_a_reauth_flow(
    hass: HomeAssistant, flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    flow_id = await start_reauth(hass, hub)

    result = await flow_tools.ha_set_integration(
        entry_id=hub.entry_id, flow_id=flow_id, abort=True
    )

    assert result["aborted"] is True
    assert config_flow_ids(hass) == []


# --- auto-backup wiring of ha_set_integration ---------------------------------


@pytest.mark.parametrize(
    ("call", "captures"),
    [("options", 1), ("abort", 0), ("log_level", 0), ("entry_settings", 0)],
)
async def test_every_flow_call_but_an_abort_captures_a_backup(
    hass: HomeAssistant,
    flow_tools: IntegrationTools,
    hub: MockConfigEntry,
    backup_settings: config.Settings,
    call: str,
    captures: int,
) -> None:
    assert await async_setup_component(hass, "logger", {})
    await loaded(hass, hub)
    snapshots = Path(backup_settings.auto_backup_dir)
    args: dict[str, Any] = {"log_level": "DEBUG"}
    if call == "options":
        args = {"config": {"string": "BAT"}}
    elif call == "entry_settings":
        args = {"entry_settings": {"title": "BAT"}}
    elif call == "abort":
        opened = await flow_tools.ha_set_integration(entry_id=hub.entry_id)
        args = {"flow_id": opened["flow_id"], "abort": True}
    before = snapshot_count(snapshots)

    result = await flow_tools.ha_set_integration(entry_id=hub.entry_id, **args)

    assert result["success"] is True
    assert snapshot_count(snapshots) - before == captures
