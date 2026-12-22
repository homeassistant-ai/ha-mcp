"""Shared registry reads over the ``ha_mcp_tools`` component gate.

Several read paths pull an entire HA registry and filter client-side for a
handful of entries: ``ha_list_floors_areas`` (two CONCURRENT but independent
``config/area_registry/list`` / ``config/floor_registry/list`` calls — a
TOCTOU window where a registry change between the two reads can misclassify
an area as orphaned/unassigned) and the auto-backup reads for label /
category / area / floor (``backup_registry_items.py``: capture, restore and diff
each read the registry). With the component, all of that becomes ONE in-process read: ``ha_mcp_tools/registries``
returns exactly the requested registry kinds (``area`` / ``floor`` / ``label``
/ ``category``) as the rows Core's own ``config/<x>_registry/list`` sends (Core's serializers,
so the consumers parse the same shape as the legacy WS list responses; see
``custom_components/ha_mcp_tools/websocket_api/registries.py::_do_registries``).

This module owns the caps-gated fetch so the routing discipline — probe caps,
send one frame, invalidate on ``unknown_command`` — lives in one place instead
of being duplicated per consumer, mirroring
``component_devices.fetch_device_via_component``. Returns ``None`` to mean "no
component answers — use Core's own lists"; a component that answers returns its
payload (only the keys for the requested registry kinds present), and one that
is outdated or fails is the tool's error (``component_failed``) unless
``legacy_component_fallback`` is on.
"""

from __future__ import annotations

import logging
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
from .no_component import no_component_only

logger = logging.getLogger(__name__)

WS_REGISTRIES = "ha_mcp_tools/registries"

_LIST_SLICES = {"area": "areas", "floor": "floors", "label": "labels"}


def _has_valid_shape(
    result: dict[str, Any],
    registries: list[str],
    category_scopes: list[str] | None,
) -> bool:
    """True if every requested slice in ``result`` is its expected list/dict shape.

    Mirrors the legacy path's ``_require_list``-style guard
    (``backup_manager.py``) but never raises; the caller reports an unexpected
    shape as the component's failure. A requested slice missing from ``result``
    entirely counts as a mismatch too: the contract is that a requested kind
    is always present (empty list, never absent) when the component answers.
    """
    for kind in registries:
        if kind == "category":
            categories = result.get("categories")
            if not isinstance(categories, dict):
                return False
            for scope in category_scopes or ():
                if not isinstance(categories.get(scope), list):
                    return False
            continue
        key = _LIST_SLICES.get(kind)
        if key is not None and not isinstance(result.get(key), list):
            return False
    return True


async def fetch_registries_via_component(
    client: Any,
    registries: list[str],
    *,
    category_scopes: list[str] | None = None,
) -> dict[str, Any] | None:
    """One ``ha_mcp_tools/registries`` read; ``None`` ⇒ use the legacy path.

    Returns the component's ``{areas: [...], floors: [...], labels: [...],
    categories: {scope: [...]}}`` payload — only the keys for the requested
    ``registries`` kinds are present (a kind not requested is absent, never an
    empty list, so a caller can't confuse "not asked for" with "asked for,
    empty"). ``category`` additionally consults ``category_scopes``: categories
    are scoped and the component REQUIRES a non-empty scope list for a category
    request, so an omitted/empty list is refused. Callers requesting ``category``
    must pass scopes.

    ``None`` when no component answers. An outdated component, a refused or
    unanswered command and a malformed response (see ``_has_valid_shape``) are
    the tool's error (``component_failed``); only with
    ``legacy_component_fallback`` on are they ``None`` too.
    """
    caps = await get_component_caps(client)
    if not component_supports(caps):
        return None
    kwargs: dict[str, Any] = {"registries": list(registries)}
    if category_scopes:
        kwargs["category_scopes"] = list(category_scopes)
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            # verify_ssl keys the client pool, so omitting it hands back a
            # DIFFERENT pooled client than the handshake probe used and a
            # self-signed setup fails the read after passing detection.
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        raw = await ws.send_command(WS_REGISTRIES, **kwargs)
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        if is_unknown_command(exc):
            invalidate_caps(client)
        component_failed(WS_REGISTRIES, f"refused: {exc!r}", exc)
        return None
    except Exception as exc:  # noqa: BLE001
        component_failed(WS_REGISTRIES, f"not answered: {exc!r}", exc)
        return None
    result = raw.get("result")
    if not isinstance(result, dict) or not _has_valid_shape(
        result, registries, category_scopes
    ):
        component_failed(WS_REGISTRIES, "malformed result")
        return None
    return result


async def registry_list_reply(client: Any, kind: str) -> dict[str, Any]:
    """What Core answers for ``config/<kind>_registry/list``, the component asked first.

    ``kind`` is ``area``, ``floor`` or ``label``. The component's rows come in
    the envelope ``send_websocket_message`` returns for the list command, so a
    caller reads either answer the same way. Without the component's answer
    Core's command is sent, and its reply or its exception is the caller's.
    """
    via_component = await fetch_registries_via_component(client, [kind])
    if via_component is not None:
        return {"success": True, "result": via_component[_LIST_SLICES[kind]]}
    return await core_registry_list_reply(client, kind)


@no_component_only
async def core_registry_list_reply(client: Any, kind: str) -> dict[str, Any]:
    """Core's ``config/<kind>_registry/list`` reply (``device`` included)."""
    reply: dict[str, Any] = await client.send_websocket_message(
        {"type": f"config/{kind}_registry/list"}
    )
    return reply


async def registry_list_rows(client: Any, kind: str) -> list[Any]:
    """The rows of :func:`registry_list_reply`; a reply that is not a success
    is raised as ``HomeAssistantCommandError``."""
    reply = await registry_list_reply(client, kind)
    if not reply.get("success"):
        raise HomeAssistantCommandError.from_reply(reply)
    rows: list[Any] = reply["result"]
    return rows


async def category_list_reply(client: Any, scope: str) -> dict[str, Any]:
    """:func:`registry_list_reply` for the categories of ``scope``."""
    via_component = await fetch_registries_via_component(
        client, ["category"], category_scopes=[scope]
    )
    if via_component is not None:
        return {"success": True, "result": via_component["categories"][scope]}
    return await _core_category_list_reply(client, scope)


@no_component_only
async def _core_category_list_reply(client: Any, scope: str) -> dict[str, Any]:
    reply: dict[str, Any] = await client.send_websocket_message(
        {"type": "config/category_registry/list", "scope": scope}
    )
    return reply
