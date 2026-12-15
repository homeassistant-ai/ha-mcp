"""Automation validation and registry reads through the component's
``ha_mcp_tools/automation_config`` command.

``validate`` runs Core's own automation validator in process, ``describe``
returns Core's trigger or condition descriptions, and ``lookup`` returns the
automation's (or a script's) registry row, the validation status Core reported
in its repair issue and the references Core's helpers find. Each helper returns
``None`` when the component did not answer, and the caller uses Core's
REST/WebSocket API instead: the capability is absent, the command was not sent
or got no answer, Core answered ``unknown_command``, the component failed, or
it reported ``unavailable`` (a Core import or part it needs is missing).
That fallback runs when no component answers or with
``legacy_component_fallback`` on; by default an outdated or failing component
is the tool's error (``component_failed``).
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from .component_api import ask_component, component_failed

logger = logging.getLogger(__name__)

WS_AUTOMATION_CONFIG = "ha_mcp_tools/automation_config"
CAPABILITY = "automation_config"


async def _automation_config(
    client: Any, action: str, **fields: Any
) -> dict[str, Any] | None:
    """The component's reply to one action; None when it gave no usable one."""
    reply = await ask_component(client, CAPABILITY, action=action, **fields)
    if reply is None:
        return None
    if reply.get("status") == "unavailable":
        logger.warning(
            "%s %s unavailable: %s", WS_AUTOMATION_CONFIG, action, reply.get("error")
        )
        component_failed(
            WS_AUTOMATION_CONFIG,
            f"{action} unavailable",
            reply if reply.get("error") else None,
        )
        return None
    return reply


async def automation_validate(
    client: Any, config: dict[str, Any]
) -> dict[str, Any] | None:
    """Core's verdict on ``config`` as ``{status, error}``."""
    reply = await _automation_config(client, "validate", config=config)
    if reply is None or reply.get("status"):
        return reply
    component_failed(WS_AUTOMATION_CONFIG, "validate: no status")
    return None


async def automation_describe(
    client: Any, kind: Literal["trigger", "condition"]
) -> dict[str, Any] | None:
    """Core's description of every registered trigger or condition, by key."""
    reply = await _automation_config(client, "describe", kind=kind)
    if reply is None:
        return None
    descriptions = reply.get("descriptions")
    if isinstance(descriptions, dict):
        return descriptions
    component_failed(WS_AUTOMATION_CONFIG, "describe: no descriptions")
    return None


async def automation_lookup(
    client: Any,
    *,
    entity_id: str | None = None,
    unique_id: str | None = None,
    domain: str = "automation",
) -> dict[str, Any] | None:
    """The automation's (or script's) ``{found, entity, loaded, validation,
    references}``."""
    fields: dict[str, str] = {}
    if entity_id is not None:
        fields["entity_id"] = entity_id
    if unique_id is not None:
        fields["unique_id"] = unique_id
    if domain == "script":
        fields["domain"] = domain
    reply = await _automation_config(client, "lookup", **fields)
    if reply is not None and not isinstance(reply.get("found"), bool):
        component_failed(WS_AUTOMATION_CONFIG, "lookup: no found flag")
        return None
    return reply
