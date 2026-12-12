"""The component's ``ha_mcp_tools/server_entry`` read.

The component reports the ID of its own in-process server entry, so
``ha_dev_manage_server`` need not probe every ``ha_mcp_tools`` entry's options
flow from the outside.
"""

from __future__ import annotations

import logging
from typing import Any

from ..client.rest_client import HomeAssistantCommandError, HomeAssistantCommandTimeout
from ..client.websocket_client import get_websocket_client
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)

logger = logging.getLogger(__name__)

WS_SERVER_ENTRY = "ha_mcp_tools/server_entry"


async def fetch_server_entry_via_component(client: Any) -> dict[str, Any] | None:
    """One ``ha_mcp_tools/server_entry`` read; ``None`` ⇒ use the legacy probe.

    Returns the component's ``{entry_id}`` payload —
    ``entry_id`` is ``None`` when no server entry exists, an AUTHORITATIVE
    verdict the component reaches in-process (its own ``DOMAIN`` entries),
    not a "try the legacy path" signal. Returns ``None`` (⇒ legacy probe) on
    capability miss, downgrade (``unknown_command`` → invalidate the cached
    caps), command error/timeout (logged), or an empty-string ``entry_id``
    (a malformed reply shape — not the component's real "no entry" signal,
    which is ``None`` — so it is not trusted as authoritative either) — same
    taxonomy as ``component_devices.fetch_device_via_component``. A
    ``HomeAssistantConnectionError`` — a pooled-WS drop, or a failed
    (re)connect — is caught here and mapped to ``None``: the legacy probe
    (``find_server_config_entry``) rides the ``send_websocket_message`` bridge,
    which answers a component-side fault rather than dying with it — so a
    transport failure must fall back rather than escape.
    """
    caps = await get_component_caps(client)
    if not component_supports(caps, "server_entry"):
        return None
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        raw = await ws.send_command(WS_SERVER_ENTRY)
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        if is_unknown_command(exc):
            invalidate_caps(client)
        component_failed(WS_SERVER_ENTRY, f"refused: {exc!r}", exc)
        return None
    except Exception as exc:  # noqa: BLE001
        # HomeAssistantConnectionError or any other error → legacy probe
        # (which rides the send_websocket_message bridge).
        component_failed(WS_SERVER_ENTRY, f"not answered: {exc!r}", exc)
        return None
    result = raw.get("result")
    if (
        not isinstance(result, dict)
        or "entry_id" not in result
        or result.get("entry_id") == ""
    ):
        component_failed(WS_SERVER_ENTRY, "malformed result")
        return None
    return result
