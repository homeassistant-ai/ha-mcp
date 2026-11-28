"""Config entry health as the integration health dialog rates it.

The installed frontend's own function rates it, run by the ``ha_mcp_tools``
component (``ha_mcp_tools/config_entry_health``). This module hands that
command the Repairs issues, system log, flows in progress and setup times as
Core's WebSocket commands return them to the dialog. Without the component
there is no rating, and the result says why.
"""

from __future__ import annotations

from typing import Any

from ..client.rest_client import (
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from .component_api import ask_component, component_serves

# The dialog's inputs that only Core's WebSocket API serves, by argument name.
_CORE_INPUTS = {
    "issues": "repairs/list_issues",
    "log": "system_log/list",
    "flows": "config_entries/flow/progress",
    "setups": "integration/setup_info",
}
NEEDS_COMPONENT = (
    "Config entry health was not read: only the installed frontend rates it, "
    "and the HA-MCP component (ha_mcp_tools) runs that code. Install or update "
    "the component to read it."
)


async def read_entry_health(client: Any, entry_id: str | None = None) -> dict[str, Any]:
    """``{"status": "available", "entries": [{entry_id, domain, title,
    health}]}`` for ``entry_id`` (every entry when ``None``), or
    ``{"status": "unavailable", "reason": ...}``."""
    if not await component_serves(client, "config_entry_health"):
        return {"status": "unavailable", "reason": NEEDS_COMPONENT}
    inputs: dict[str, Any] = {}
    for name, command in _CORE_INPUTS.items():
        reply = await client.send_websocket_message({"type": command})
        if not reply.get("success"):
            return {
                "status": "unavailable",
                "reason": f"Config entry health was not read: {command} failed: "
                f"{reply.get('error')}",
            }
        inputs[name] = reply.get("result")
    if entry_id is not None:
        inputs["entry_id"] = entry_id
    try:
        rated = await ask_component(client, "config_entry_health", **inputs)
    except HomeAssistantCommandTimeout, HomeAssistantConnectionError:
        # A failed component read counts as no component (custom-component.md).
        rated = None
    if rated is None or rated.get("status") not in ("available", "unavailable"):
        return {"status": "unavailable", "reason": NEEDS_COMPONENT}
    return rated
