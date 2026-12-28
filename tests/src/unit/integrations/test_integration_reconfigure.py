"""Reconfiguring a config entry through ``ha_set_integration(reconfigure=True)``.

The entry's reconfigure flow is a test integration's own, run by Core's flow
manager, and the reload after the change is the one Core runs. A reconfigure
is identified by its entry_id alone; what Core's own flow tool refuses, Core
refuses. A finished flow's entry state for an entry with no device or
unique_id: test_tools_integrations_set.py.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.tools.integration_flow_steps import unsent_answers_warning
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._tool_errors import rejected_call_body
from ._integration_reconfigure_core import (
    HUB,
    NEW_HOST,
    PLAIN,
    SECOND_FORM_HOST,
    Hub,
    HubWorld,
    add_hub,
    config_flows,
)
from ._integration_reconfigure_core import hub as hub
from ._integration_reconfigure_core import tools as tools
from ._integration_reconfigure_core import world as world

APPLY = {"host": NEW_HOST, "reload": True}


def _reconfigure(entry: MockConfigEntry) -> dict[str, object]:
    """The arguments of a reconfigure call on ``entry``."""
    return {"entry_id": entry.entry_id, "reconfigure": True}


# --- what a finished reconfigure reports ------------------------------------


@pytest.mark.parametrize(
    ("outcome", "state"),
    [("setup_retry", "setup_retry"), ("no-reload", "loaded")],
)
@pytest.mark.parametrize("call", ["submit", "re-read"])
async def test_a_finished_reconfigure_reports_the_state_after_the_reload(
    hass: HomeAssistant,
    tools: IntegrationTools,
    hub: Hub,
    world: HubWorld,
    outcome: str,
    state: str,
    call: str,
) -> None:
    """The state the reload Core runs leaves the entry in, or the state it
    keeps when Core runs none; a re-read that finishes a flow whose progress
    step ended between calls reports the same."""
    if outcome != "no-reload":
        world.setup_error = ConfigEntryNotReady("host unreachable")
    answer = {"host": NEW_HOST, "reload": outcome != "no-reload"}

    if call == "submit":
        result = await tools.ha_set_integration(
            config=answer, **_reconfigure(hub.entry)
        )
    else:
        world.applied.clear()
        waiting = await tools.ha_set_integration(
            config=answer, **_reconfigure(hub.entry)
        )
        assert waiting["step"]["type"] == "progress"
        world.applied.set()
        await hass.async_block_till_done()
        result = await tools.ha_set_integration(
            flow_id=waiting["flow_id"], **_reconfigure(hub.entry)
        )

    assert (result["entry_state"], result["entry_updated"]) == (state, True)
    assert hub.entry.data["host"] == NEW_HOST


async def test_a_reconfigure_answered_with_another_form_reports_no_state(
    tools: IntegrationTools, hub: Hub
) -> None:
    """Only a finished flow reports the entry: a second form applied nothing."""
    result = await tools.ha_set_integration(
        config={"host": SECOND_FORM_HOST, "reload": True}, **_reconfigure(hub.entry)
    )

    assert result["step"]["step_id"] == "confirm"
    assert "entry_state" not in result
    assert hub.entry.data["host"] == "old"


# --- the flow ------------------------------------------------------------------


async def test_the_client_opens_cores_reconfigure_flow_for_the_entry(
    hass: HomeAssistant, core_client: HomeAssistantClient, hub: Hub
) -> None:
    """Naming the entry makes Core open the flow with the reconfigure source."""
    started = await core_client.start_reconfigure_flow(HUB, hub.entry.entry_id)

    (flow,) = config_flows(hass)
    assert flow["flow_id"] == started["flow_id"]
    assert flow["context"]["source"] == "reconfigure"
    assert flow["context"]["entry_id"] == hub.entry.entry_id
    assert started["step_id"] == "reconfigure"


async def test_an_entry_whose_integration_cannot_reconfigure_is_refused(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    entry = MockConfigEntry(domain=PLAIN)
    entry.add_to_hass(hass)

    await rejected_call_body(
        tools.ha_set_integration(config=APPLY, **_reconfigure(entry))
    )

    assert config_flows(hass) == []


async def test_a_flow_core_aborts_as_it_opens_is_returned_and_submits_nothing(
    hass: HomeAssistant, tools: IntegrationTools
) -> None:
    """An abort is how Core ends a reconfigure flow either way, so it is
    returned with the entry unchanged, never judged by its reason."""
    entry = add_hub(hass, opens="abort")

    result = await tools.ha_set_integration(config=APPLY, **_reconfigure(entry))

    assert result["step"]["reason"] == "cannot_connect"
    assert result["warnings"] == [unsent_answers_warning(1)]
    assert entry.data["host"] == "old"


async def test_home_assistant_unreachable_is_a_structured_error_for_the_entry(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tools: IntegrationTools,
    hub: Hub,
) -> None:
    with patch.object(
        core_client,
        "get_config_entry",
        AsyncMock(side_effect=HomeAssistantConnectionError("HA unreachable")),
    ):
        body = await rejected_call_body(
            tools.ha_set_integration(config=APPLY, **_reconfigure(hub.entry))
        )

    assert body["success"] is False
    assert body["error"]["code"]
    assert body["entry_id"] == hub.entry.entry_id
    assert config_flows(hass) == []
