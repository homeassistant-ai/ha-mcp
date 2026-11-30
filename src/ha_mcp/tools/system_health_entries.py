"""The config flow and config entry sections of ``ha_get_system_health``.

``config_flows`` is the list of flows no user started (discovered devices,
re-authentication requests). ``config_entry_health`` lists the entries whose
health the integration health dialog rates other than ok, rated by the
installed frontend's own function through the component.
"""

from __future__ import annotations

from typing import Any

from .config_flows_in_progress import read_flows_in_progress
from .integration_entry_health import read_entry_health


async def add_config_flows(client: Any, result: dict[str, Any]) -> None:
    failure: list[str] = []
    flows = await read_flows_in_progress(client, failure)
    result["config_flows"] = (
        {"error": failure[0]}
        if flows is None
        else {"flows": flows, "count": len(flows)}
    )


async def add_config_entry_health(client: Any, result: dict[str, Any]) -> None:
    rated = await read_entry_health(client)
    if rated["status"] != "available":
        result["config_entry_health"] = {"error": rated["reason"]}
        return
    attention = [e for e in rated["entries"] if e["health"].get("status") != "ok"]
    result["config_entry_health"] = {"entries": attention, "count": len(attention)}
