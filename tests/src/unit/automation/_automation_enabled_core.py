"""An automation on a real ``hass`` for the ``enabled`` / ``run_actions`` tests.

``morning_tools`` gives the automation tools on the server's own client, with
Core holding ``automation.morning`` (config id ``morning-id``) in
automations.yaml. Its action fires ``morning_ran`` with the config's
``version``, so a test sees which version of the actions ran.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import Settings
from ha_mcp.tools import (
    automation_runtime,
    ws_waiters,
)
from ha_mcp.tools.tools_config_automations import AutomationConfigTools

from .._automation_core import load_automations_file
from .._config_writes import automation_tools

ENTITY_ID = "automation.morning"
CONFIG_ID = "morning-id"
RAN = "morning_ran"


def morning(version: int = 1, **changes: Any) -> dict[str, Any]:
    """The automation's config (without its id) whose actions are ``version``."""
    return {
        "alias": "Morning",
        "triggers": [{"trigger": "event", "event_type": "wake_up"}],
        "actions": [{"event": RAN, "event_data": {"version": version}}],
        **changes,
    }


async def morning_tools(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    *also: dict[str, Any],
) -> AutomationConfigTools:
    """The automation tools, with Core running the morning automation (on)
    and the automations in ``also``."""
    tools = await automation_tools(hass, client, monkeypatch)
    await load_automations_file(
        hass, "automations.yaml", [{"id": CONFIG_ID, **morning()}, *also]
    )
    assert state_of(hass) == "on"
    return tools


def state_of(hass: HomeAssistant, entity_id: str = ENTITY_ID) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


async def turn_off_in_core(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "automation", "turn_off", {"entity_id": ENTITY_ID}, blocking=True
    )


async def set_automation(
    tools: AutomationConfigTools, **arguments: Any
) -> dict[str, Any]:
    """``ha_config_set_automation`` without the skill files attached."""
    arguments.setdefault("MandatoryBPS", False)
    result: dict[str, Any] = await tools.ha_config_set_automation(**arguments)
    return result


async def config_hash(tools: AutomationConfigTools, entity_id: str) -> str:
    """The hash ``ha_config_get_automation`` reports for the stored config."""
    current = await tools.ha_config_get_automation(entity_id=entity_id)
    return str(current["config_hash"])


@contextmanager
def registration_polls() -> Iterator[AsyncMock]:
    """Spy on the tool's poll for an automation's entity by config id, cut to
    a moment; the real poll still reads Core."""
    poll = functools.partial(
        ws_waiters.wait_for_automation_entity_by_unique_id, timeout=0.1
    )
    with patch.object(
        automation_runtime,
        "wait_for_automation_entity_by_unique_id",
        AsyncMock(wraps=poll),
    ) as spy:
        yield spy


def snapshots(settings: Settings) -> list[str]:
    """The auto-backup snapshots written so far."""
    directory = Path(settings.auto_backup_dir)
    return sorted(path.name for path in directory.rglob("*.yaml"))
