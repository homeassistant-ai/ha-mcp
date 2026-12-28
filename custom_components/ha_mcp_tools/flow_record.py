"""Core's own record of a flow in progress.

Core's flow tools answer a flow's step but not what the flow was started for:
its source, the entry a reconfigure flow edits, or the issue a Repairs fix
flow fixes. The flow manager holding the flow knows them, and ``flow_step.py``
returns them with every step.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowManager

# Wire name -> the attribute of ``hass.config_entries`` holding that manager.
_MANAGERS = {"config": "flow", "options": "options", "subentries": "subentries"}
_REPAIRS = "repairs"
# Wire name -> the kind of flow that manager holds, as the server names it.
_KINDS = {
    "config": "config",
    "options": "options",
    "subentries": "subentry",
    _REPAIRS: "repair",
}


def flow_manager(hass: HomeAssistant, name: str) -> FlowManager[Any, Any, Any] | None:
    if name == _REPAIRS:
        from homeassistant.components.repairs import repairs_flow_manager

        if _REPAIRS not in hass.config.components:
            return None
        return repairs_flow_manager(hass)
    manager: FlowManager[Any, Any, Any] = getattr(hass.config_entries, _MANAGERS[name])
    return manager


def _kind(manager: str, source: str | None) -> str:
    """What the flow is for; the config manager also holds the flows that
    reconfigure or reauthenticate an entry."""
    from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE

    if manager == "config" and source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
        return source
    return _KINDS[manager]


def flow_record(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The kind, handler, source, entry and issue of ``flow_id`` in ``manager``."""
    from homeassistant.data_entry_flow import UnknownFlow

    manager = flow_manager(hass, msg["manager"])
    if manager is None:  # Repairs is not set up, so it holds no flow.
        return {"found": False}
    try:
        flow = manager.async_get(msg["flow_id"])
    except UnknownFlow:
        return {"found": False}
    context = flow["context"]
    handler = flow["handler"]
    return {
        "found": True,
        "kind": _kind(msg["manager"], context.get("source")),
        # A subentry flow's handler is the pair (entry_id, subentry_type).
        "handler": list(handler) if isinstance(handler, tuple) else handler,
        "source": context.get("source"),
        "entry_id": context.get("entry_id"),
        "subentry_id": context.get("subentry_id"),
        "issue_id": context.get("issue_id"),
    }
