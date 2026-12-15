"""Shared device-registry reads over the ``ha_mcp_tools`` component gate.

Several tools resolve a device the same wasteful way today — pull the ENTIRE
device registry and filter for one entry (``ha_get_device`` single lookup,
``ha_remove_device``'s body and the ``@with_auto_backup`` capture read). When
the component advertises the ``device_get`` / ``device_list`` capabilities,
that whole-registry dump becomes a single in-process read: ``device_get`` returns one ``DeviceEntry.dict_repr`` by
id, ``device_list`` returns them all — each a ``config/device_registry/list``
element, with the area Core places the device in as ``effective_area_id``:
beside the device in ``device_get``, in the row in ``device_list`` (see
``custom_components/ha_mcp_tools/websocket_api/lookups.py``). Consumers keep their own
transforms over that raw shape.

This module owns the caps-gated fetch so the routing discipline — probe caps,
send one frame, invalidate on ``unknown_command``, fall back to the legacy path
on any component error — lives in one place instead of being duplicated per
consumer (the pattern ``search.state.fetch_states_via_component`` established
for the ``states`` capability). Both helpers return ``None`` to mean "component
unavailable — use the legacy path"; a component that answers authoritatively
returns its payload (with ``device`` possibly ``None`` for "no such device").

``device_get`` also carries an opt-in per-device entity join: with
``include_entities`` the component returns the device's
``config/entity_registry/list``-shaped rows as a SIBLING ``entities`` key, so a
single-device lookup no longer dumps the whole entity registry to list one
device's entities. ``None`` is the miss when no component answers. Each caller
decides what that miss means: ``ha_get_device`` reads the full device list
(:func:`device_list_reply`) and the entity registry, the scene capture refuses.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
)
from ..client.websocket_client import get_websocket_client
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from .component_registries import core_registry_list_reply
from .no_component import no_component_only

logger = logging.getLogger(__name__)

WS_DEVICE_GET = "ha_mcp_tools/device_get"
WS_DEVICE_LIST = "ha_mcp_tools/device_list"


async def fetch_device_via_component(
    client: Any, device_id: str, *, include_entities: bool = False
) -> dict[str, Any] | None:
    """One ``ha_mcp_tools/device_get`` read; ``None`` ⇒ use the legacy path.

    Returns the component's ``{"device": <raw dict> | None}`` payload (the raw
    ``DeviceEntry.dict_repr`` for the id, byte-identical to a
    ``config/device_registry/list`` element), with the ``effective_area_id`` of a
    found device as a sibling key, or ``None`` when the component lacks
    the ``device_get`` capability, was downgraded (``unknown_command`` →
    invalidate the cached caps), or errored (logged). A component that answers
    with ``{"device": None}`` is authoritative — the device does not exist — so
    the caller must distinguish that from a ``None`` return (which means "component
    unavailable, fall back"). Falls back **silently**: the legacy path returns the
    byte-identical device either way and the ``log.warning`` preserves operator
    visibility. A
    ``HomeAssistantConnectionError`` — a pooled-WS drop, or a failed
    (re)connect — is caught here and mapped to ``None``: the consumers' legacy
    paths ride the ``send_websocket_message`` bridge (registry tools) or a
    dedicated one-shot WS
    client (the auto-backup capture) — NOT this pooled socket — so a transport
    failure must fall back rather than block a tool / a wrapped write.

    With ``include_entities`` the payload also carries a sibling ``entities`` list
    (the device's ``config/entity_registry/list``-shaped rows), so a single-device
    lookup that needs the device's entities skips the whole-entity-registry dump.
    ``include_entities`` is only sent when true, so the frames of callers that need
    only the device (capture / remove) are unchanged.

    Each fallback named here runs when no component answers or with
    ``legacy_component_fallback`` on; by default an outdated or failing component is
    the tool's error (``component_failed``).
    """
    caps = await get_component_caps(client)
    if not component_supports(caps, "device_get"):
        return None
    kwargs: dict[str, Any] = {"device_id": device_id}
    if include_entities:
        kwargs["include_entities"] = True
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            # verify_ssl keys the client pool, so omitting it hands back a
            # DIFFERENT pooled client than the capability probe used and a
            # self-signed setup fails the read after passing detection.
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        raw = await ws.send_command(WS_DEVICE_GET, **kwargs)
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        if is_unknown_command(exc):
            invalidate_caps(client)
        component_failed(WS_DEVICE_GET, f"refused: {exc!r}", exc)
        return None
    except Exception as exc:  # noqa: BLE001
        # HomeAssistantConnectionError: a pooled-WS drop or a failed
        # (re)connect. The legacy paths ride the send_websocket_message bridge /
        # a dedicated capture socket, so fall back to legacy; if the transport
        # itself is dead the bridge raises there in turn (#1947).
        component_failed(WS_DEVICE_GET, f"not answered: {exc!r}", exc)
        return None
    result = raw.get("result")
    if not isinstance(result, dict) or "device" not in result:
        component_failed(WS_DEVICE_GET, "malformed result")
        return None
    return result


async def fetch_device_list_via_component(client: Any) -> dict[str, Any] | None:
    """One ``ha_mcp_tools/device_list`` read; ``None`` ⇒ use the legacy path.

    Returns the component's ``{"devices": [<row>, ...]}`` payload (each a
    ``config/device_registry/list`` row plus ``effective_area_id``) or ``None`` on
    capability miss, downgrade (``unknown_command`` → invalidate caps), command
    error/timeout, or a connection-establishment failure (all logged) — same
    error-taxonomy and silent fallback as :func:`fetch_device_via_component`.

    Each fallback named here runs when no component answers or with
    ``legacy_component_fallback`` on; by default an outdated or failing component is
    the tool's error (``component_failed``).
    """
    caps = await get_component_caps(client)
    if not component_supports(caps, "device_list"):
        return None
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            # verify_ssl keys the client pool, so omitting it hands back a
            # DIFFERENT pooled client than the capability probe used and a
            # self-signed setup fails the read after passing detection.
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        raw = await ws.send_command(WS_DEVICE_LIST)
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        if is_unknown_command(exc):
            invalidate_caps(client)
        component_failed(WS_DEVICE_LIST, f"refused: {exc!r}", exc)
        return None
    except Exception as exc:  # noqa: BLE001
        # HomeAssistantConnectionError or any other error → legacy (the
        # legacy device list rides the send_websocket_message bridge).
        component_failed(WS_DEVICE_LIST, f"not answered: {exc!r}", exc)
        return None
    result = raw.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("devices"), list):
        component_failed(WS_DEVICE_LIST, "malformed result")
        return None
    return result


async def device_list_reply(client: Any) -> dict[str, Any]:
    """The device registry as a ``config/device_registry/list`` reply, each row
    with Core's ``effective_area_id``; the component is asked first."""
    via_component = await fetch_device_list_via_component(client)
    if via_component is not None:
        return {"success": True, "result": via_component["devices"]}
    return await _core_device_list_reply(client)


@no_component_only
async def _core_device_list_reply(client: Any) -> dict[str, Any]:
    """Core's own list, which leaves the effective area out: the device's own
    area, for a child device without one its parent's."""
    reply = await core_registry_list_reply(client, "device")
    if not reply.get("success"):
        return reply
    rows = reply["result"]
    own = {row["id"]: row["area_id"] for row in rows}
    return {
        **reply,
        "result": [
            {
                **row,
                "effective_area_id": row["area_id"]
                if row["area_id"] is not None
                else own.get(row.get("parent_device_id")),
            }
            for row in rows
        ],
    }


def device_areas(rows: Iterable[Mapping[str, Any]]) -> dict[str, str | None]:
    """``{device id: effective_area_id}`` of :func:`device_list_reply`'s rows."""
    return {row["id"]: row["effective_area_id"] for row in rows}


def entity_area(
    entry: Mapping[str, Any], areas: Mapping[str, str | None]
) -> str | None:
    """The area of an entity-registry row: its own, else its device's."""
    own: str | None = entry.get("area_id")
    return own if own is not None else areas.get(entry.get("device_id") or "")
