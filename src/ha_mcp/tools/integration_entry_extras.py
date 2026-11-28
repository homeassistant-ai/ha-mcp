"""What ``ha_get_integration(entry_id=...)`` adds to the entry row.

Every read carries the flows Home Assistant has in progress for the entry (a
reauth flow) and the integration's manifest (``manifest/get``). On request it
adds Core's ``search/related`` answer (the entry's devices, entities and what
refers to them), the entry's health as the integration health dialog rates it,
and the entry's reconfigure step.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from .config_entry_flow_errors import FlowRef
from .config_flows_in_progress import flows_of_entry, read_flows_in_progress
from .config_helpers.describe import describe_step
from .integration_entry_health import read_entry_health

logger = logging.getLogger(__name__)


async def _ws_result(client: Any, message: dict[str, Any], warnings: list[str]) -> Any:
    """One WebSocket read; its failure becomes a warning naming the command."""
    try:
        result = await client.send_websocket_message(message)
    except Exception as exc:
        logger.warning("%s failed", message["type"], exc_info=True)
        warnings.append(f"{message['type']} failed: {exc}")
        return None
    if not result.get("success"):
        warnings.append(f"{message['type']} failed: {result.get('error')}")
        return None
    return result.get("result")


async def _reconfigure_schema(
    client: Any, entry: dict[str, Any], entry_id: str, warnings: list[str]
) -> dict[str, Any] | None:
    """Open the entry's reconfigure flow, describe its first step, abort it.
    A failed probe keeps the rest of the read, as the options schema's does."""
    domain = entry.get("domain")
    try:
        step = await client.start_reconfigure_flow(domain, entry_id)
        described = await describe_step(
            client,
            step,
            flow=FlowRef(domain, "config", entry_id),
            menu_choice=None,
            submit=client.submit_config_flow_step,
            abort=client.abort_config_flow,
            menu_note="Pick one with ha_set_integration(entry_id=..., "
            "reconfigure=True, menu_choice=...).",
        )
    except ToolError:
        raise
    except Exception as exc:
        logger.warning("reconfigure schema of %s failed", entry_id, exc_info=True)
        warnings.append(
            f"reconfigure schema probe failed for {entry_id}: "
            f"{type(exc).__name__}: {exc} — 'reconfigure_schema' is missing"
        )
        return None
    warnings.extend(described.pop("warnings", None) or [])
    return described


async def _attach_related(
    client: Any, resp: dict[str, Any], entry_id: str, warnings: list[str]
) -> None:
    message = {
        "type": "search/related",
        "item_type": "config_entry",
        "item_id": entry_id,
    }
    if (related := await _ws_result(client, message, warnings)) is not None:
        resp["related"] = related


async def _attach_health(
    client: Any, resp: dict[str, Any], entry_id: str, warnings: list[str]
) -> None:
    rated = await read_entry_health(client, entry_id)
    if rated["status"] == "available":
        resp["health"] = rated["entries"][0]["health"]
    else:
        warnings.append(rated["reason"])


async def attach_entry_extras(
    client: Any,
    resp: dict[str, Any],
    entry_id: str,
    *,
    include_related: bool,
    include_health: bool,
    include_reconfigure_schema: bool,
) -> None:
    entry = resp.get("entry") or {}
    warnings: list[str] = []
    flows, manifest = await asyncio.gather(
        read_flows_in_progress(client, warnings),
        _ws_result(
            client,
            {"type": "manifest/get", "integration": entry.get("domain")},
            warnings,
        ),
    )
    if flows is not None:
        resp["flows_in_progress"] = flows_of_entry(flows, entry_id)
    if manifest is not None:
        resp["manifest"] = manifest
    if include_related:
        await _attach_related(client, resp, entry_id, warnings)
    if include_health:
        await _attach_health(client, resp, entry_id, warnings)
    if include_reconfigure_schema:
        if not entry.get("supports_reconfigure"):
            warnings.append(
                f"include_reconfigure_schema ignored: {entry_id} has no "
                "reconfigure flow (supports_reconfigure is false)"
            )
        elif schema := await _reconfigure_schema(client, entry, entry_id, warnings):
            resp["reconfigure_schema"] = schema
    if warnings:
        resp.setdefault("warnings", []).extend(warnings)
