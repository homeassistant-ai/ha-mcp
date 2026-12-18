"""Config flows Home Assistant has in progress that no user started.

Discovered devices (zeroconf, Bluetooth, Supervisor and others) and
re-authentication requests wait here until someone answers or ignores them, as
the Integrations page lists them. Core's ``config_entries/flow/progress`` only
reads its flow manager: no flow is opened and no integration code runs.
"""

from __future__ import annotations

import logging
from typing import Any

from ..errors import ErrorCode, create_error_response
from .config_entry_flow import refuse_component_entry
from .helpers import raise_core_refusal, raise_tool_error

logger = logging.getLogger(__name__)


async def read_flows_in_progress(
    client: Any, warnings: list[str] | None = None
) -> list[dict[str, Any]] | None:
    """Core's ``config_entries/flow/progress`` rows; ``None`` when the read
    failed, with the failure added to ``warnings``."""
    try:
        result = await client.send_websocket_message(
            {"type": "config_entries/flow/progress"}
        )
    except Exception as exc:
        logger.warning("config_entries/flow/progress failed", exc_info=True)
        failure = str(exc)
    else:
        rows = result.get("result") if result.get("success") else None
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
        failure = str(result.get("error"))
    if warnings is not None:
        warnings.append(
            f"config flows in progress unread: config_entries/flow/progress failed: {failure}"
        )
    return None


def _context(flow: dict[str, Any]) -> dict[str, Any]:
    context = flow.get("context")
    return context if isinstance(context, dict) else {}


def flows_of_entry(flows: list[dict[str, Any]], entry_id: str) -> list[dict[str, Any]]:
    """The flows Core opened for config entry ``entry_id`` (a reauth flow)."""
    return [flow for flow in flows if _context(flow).get("entry_id") == entry_id]


def flows_of_domain(
    flows: list[dict[str, Any]], domain: str | None
) -> list[dict[str, Any]]:
    return [flow for flow in flows if domain is None or flow.get("handler") == domain]


def reject_ignore_conflicts(
    domain: str | None, flow_id: str | None, others: dict[str, Any]
) -> None:
    """ignore takes the discovered flow's domain and flow_id, nothing else."""
    given = sorted(name for name, value in others.items() if value)
    if not domain or not flow_id or given:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "ignore applies with domain and flow_id only"
                + (f"; drop {', '.join(given)}" if given else ""),
                suggestions=[
                    (
                        "Example: ha_set_integration(domain='matter', "
                        "flow_id='...', ignore='Matter')"
                    )
                ],
            )
        )


def _refuse(code: ErrorCode, message: str, suggestion: str, **context: Any) -> None:
    raise_tool_error(
        create_error_response(code, message, suggestions=[suggestion], context=context)
    )


def _check_ignorable(
    flows: list[dict[str, Any]] | None, domain: str, flow_id: str, failure: list[str]
) -> None:
    if flows is None:
        _refuse(
            ErrorCode.SERVICE_CALL_FAILED,
            f"Could not read the flows in progress ({failure[0]}). Nothing was ignored",
            "Retry; check the Home Assistant connection if it keeps failing.",
            flow_id=flow_id,
            domain=domain,
        )
        return
    flow = next((f for f in flows if f.get("flow_id") == flow_id), None)
    if flow is None or flow.get("handler") != domain:
        handler = f" (it is a flow of {flow.get('handler')!r})" if flow else ""
        _refuse(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"Home Assistant lists no flow {flow_id!r} of {domain!r} in "
            f"progress{handler}. Nothing was ignored",
            "ha_get_integration(include_flows=True) lists the flows in progress "
            "with their handler",
            flow_id=flow_id,
            domain=domain,
        )
    elif _context(flow).get("entry_id") or _context(flow).get("source") == "reauth":
        # HA-MCP policy: Core replaces an existing entry with the ignore entry
        # it creates for the same unique_id, so ignoring an entry's reauth flow
        # would remove that entry.
        _refuse(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Flow {flow_id!r} is a re-authentication request of an existing "
            "entry, not a discovered device. Nothing was ignored",
            "Answer it with ha_set_integration(entry_id=<context.entry_id>, "
            "flow_id=...), or end it with abort=True.",
            flow_id=flow_id,
            domain=domain,
        )


async def _domain_entries(
    client: Any, domain: str
) -> tuple[list[dict[str, Any]] | None, str]:
    """Core's ``config_entries/get`` rows of ``domain``, or ``None`` and why
    the read failed."""
    try:
        result = await client.send_websocket_message(
            {"type": "config_entries/get", "domain": domain}
        )
    except Exception as exc:
        logger.warning("config_entries/get failed", exc_info=True)
        return None, str(exc)
    rows = result.get("result") if result.get("success") else None
    if isinstance(rows, list):
        return [row for row in rows if isinstance(row, dict)], ""
    return None, str(result.get("error"))


async def ignore_flow(
    client: Any, domain: str, flow_id: str, title: str
) -> dict[str, Any]:
    """Ignore discovered flow ``flow_id`` of ``domain``, as the Integrations
    page's Ignore does. Core answers with nothing, so the entries it lists for
    ``domain`` afterwards that were not there before are returned as
    ``entries``, as Core serves them."""
    refuse_component_entry(domain, action="ignore a flow of")
    failure: list[str] = []
    _check_ignorable(
        await read_flows_in_progress(client, failure), domain, flow_id, failure
    )
    before, unread = await _domain_entries(client, domain)
    if before is None:
        _refuse(
            ErrorCode.SERVICE_CALL_FAILED,
            f"Could not read the entries of {domain!r} ({unread}). Nothing was ignored",
            "Retry; check the Home Assistant connection if it keeps failing.",
            flow_id=flow_id,
            domain=domain,
        )
    known = {row.get("entry_id") for row in before or []}
    context = {"flow_id": flow_id, "domain": domain}
    result = await client.send_websocket_message(
        {"type": "config_entries/ignore_flow", "flow_id": flow_id, "title": title}
    )
    if not result.get("success"):
        raise_core_refusal(
            f"Home Assistant refused to ignore flow {flow_id!r}",
            result,
            context,
            ["End the flow with abort=True instead."]
            if result.get("error_code") == "no_unique_id"
            else None,
        )
    response: dict[str, Any] = {**context, "success": True, "title": title}
    after, unread = await _domain_entries(client, domain)
    if after is None:
        response["warnings"] = [
            (
                f"Flow {flow_id!r} was ignored, but the entries of {domain!r} "
                f"were not read back: {unread}"
            )
        ]
    else:
        response["entries"] = [row for row in after if row.get("entry_id") not in known]
    return response
