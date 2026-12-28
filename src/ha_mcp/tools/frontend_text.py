"""What Home Assistant's own pages say in a situation a tool reports."""

from __future__ import annotations

from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantError
from ..errors import ErrorCode, create_error_response
from .component_api import ask_component, raise_malformed_reply
from .helpers import note_unread

WS_FRONTEND_TEXT = "ha_mcp_tools/frontend_text"
_EDITOR = "ui.panel.config.automation.editor."


async def frontend_text(client: Any, key: str, **values: str) -> str | None:
    """The installed frontend's text for ``key``, which the component reads; None
    on an installation without the component. A component that fails the read,
    or a frontend without the text, is that error."""
    reply = await ask_component(client, "frontend_text", key=key, values=values)
    if reply is None:
        return None
    text = reply.get("text")
    if not isinstance(text, str) or not text:
        raise_malformed_reply(WS_FRONTEND_TEXT, f"the installed frontend has no {key}")
    return text


async def frontend_text_after_write(
    client: Any, key: str, warnings: list[str], **values: str
) -> str | None:
    """:func:`frontend_text` for a note beside a write that landed: a failed
    read is a warning, never a failed write."""
    try:
        return await frontend_text(client, key, **values)
    except (ToolError, HomeAssistantError) as failed:
        note_unread(warnings, f"the frontend's text {key}", failed)
        return None


async def entity_unavailable_error(
    client: Any,
    entity_id: str,
    state: str,
    suggestion: str,
    *,
    unread: list[str] | None = None,
) -> dict[str, Any]:
    """The refusal of a service call on an entity whose ``state`` is unavailable,
    to raise or to list for one of several: Core's service skips it and still
    answers success. In the frontend's words; without the component, the entity
    and the state Core gave. One of several takes ``unread``: a text that
    cannot be read is noted there, and the others go on."""
    key = "ui.panel.lovelace.warning.entity_unavailable"
    if unread is None:
        text = await frontend_text(client, key, entity=entity_id)
    else:
        text = await frontend_text_after_write(client, key, unread, entity=entity_id)
    error = create_error_response(
        ErrorCode.ENTITY_UNAVAILABLE,
        text or f"{entity_id}: {state}",
        context={"entity_id": entity_id},
        suggestions=[suggestion],
    )
    return error


async def note_not_set_up(client: Any, result: dict[str, Any], domain: str) -> None:
    """Mark a saved config that got no entity (``entity_not_verified``), so
    nothing asked for beyond saving was done, and warn as the editor does."""
    result["entity_not_verified"] = True
    warnings: list[str] = result.setdefault("warnings", [])
    key = f"{_EDITOR}new_automation_setup_failed_text"
    text = await frontend_text_after_write(
        client, key, warnings, type=domain, types=f"{domain}s"
    )
    if text and text not in warnings:
        warnings.append(text)
    if not warnings:
        del result["warnings"]
