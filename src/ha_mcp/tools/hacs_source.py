"""The Marketplace's download source: the options flow of its config entry.

Core's Marketplace options flow is one form whose select names the download
profiles, the panel's "Download source". The read opens that flow, returns
Core's form as ``flow_preview`` and ends it; the write answers it one step per
call. A saved source returns the form read again, as Core's answer to a
finished options flow does not carry what it saved, and, with the
ha_mcp_tools component, the entry's state after the reload Core runs.
"""

from typing import Any

from .._vendor.fastmcp.exceptions import ToolError
from .hacs_backend import abort_flow_id, flow_data, marketplace_entry
from .helpers import extract_tool_error_message
from .integration_flow_steps import (
    FlowTarget,
    abort_flow,
    advance_flow,
    options_target,
    preview_flow,
    step_response,
)

_READ = {"action": "download_source"}
_WRITE = {"action": "set_download_source"}


async def _target(ws_client: Any, client: Any, action: dict[str, Any]) -> FlowTarget:
    entry = await marketplace_entry(ws_client, action)
    return await options_target(client, str(entry["entry_id"]))


async def _form(client: Any, target: FlowTarget) -> dict[str, Any]:
    """Core's options form as ``flow_preview``, with any ``warnings``."""
    preview = await preview_flow(client, target)
    return {
        "flow_preview": preview.step,
        **({"warnings": preview.warnings} if preview.warnings else {}),
    }


async def download_source(ws_client: Any, client: Any) -> dict[str, Any]:
    target = await _target(ws_client, client, _READ)
    return {**_READ, "entry_id": target.entry_id, **await _form(client, target)}


async def set_download_source(
    ws_client: Any,
    *,
    client: Any,
    config: dict[str, Any] | None,
    flow_id: str | None,
    abort: bool | None,
) -> dict[str, Any]:
    target = await _target(ws_client, client, _WRITE)
    if abort:
        return flow_data(
            _WRITE, await abort_flow(client, target, abort_flow_id(flow_id))
        )
    outcome = await advance_flow(client, target, flow_id=flow_id, config=config)
    if outcome.is_open:
        return flow_data(_WRITE, await step_response(client, target, outcome))
    warnings = list(outcome.warnings)
    if outcome.entry_state not in (None, "loaded"):
        warnings.append(
            f"The Marketplace reloaded with the saved source and is now "
            f"'{outcome.entry_state}', not loaded"
            + (f": {outcome.entry_reason}." if outcome.entry_reason else ".")
        )
    try:
        saved = await _form(client, target)
    except ToolError as err:
        # The source is saved; only the read-back failed.
        saved = {}
        warnings.append(
            f"The saved form could not be read back: {extract_tool_error_message(err)}"
        )
    warnings += saved.pop("warnings", [])
    return {
        **_WRITE,
        "entry_id": target.entry_id,
        "step": outcome.step,
        "entry_state": outcome.entry_state,
        "entry_updated": outcome.entry_updated,
        **saved,
        "message": "Home Assistant saved the download source; flow_preview, "
        "when present, is the form read back from it, with the saved choice "
        "shown.",
        **({"warnings": warnings} if warnings else {}),
    }
