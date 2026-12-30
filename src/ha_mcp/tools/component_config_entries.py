"""Config-entry reads over the ``ha_mcp_tools`` component gate.

The component's ``config_entries`` command returns Core's
``ConfigEntry.as_json_fragment`` rows plus ``unique_id``, the entry's
materialized ``options`` (secret-scrubbed) and its ``subentries`` identity rows.
:func:`fetch_config_entries` is the one reader of that command, following the
routing discipline the sibling component modules established: the handshake, send
one frame and invalidate on ``unknown_command``. A failed component read is a
tool error by default.

``unique_id`` is the field no other source has: Home Assistant withholds it
from every config-entry endpoint — the REST list, ``config_entries/get`` and
``config_entries/get_single`` all serialize ``ConfigEntry.as_json_fragment``,
which has no ``unique_id`` key — so the component, which holds the live
``ConfigEntry``, is the only source of it.
"""

from __future__ import annotations

import logging
from typing import Any, NamedTuple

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

logger = logging.getLogger(__name__)

WS_CONFIG_ENTRIES = "ha_mcp_tools/config_entries"


# Counterpart of the component's own SCRUB_DEGRADED_WARNING (websocket_api/secrets.py).
SCRUB_DEGRADED_WARNING = (
    "secrets.yaml could not be read, so config entry options in this response "
    "were not scrubbed of resolved !secret values."
)


class ComponentEntries(NamedTuple):
    """One trusted ``config_entries`` answer."""

    rows: list[dict[str, Any]]
    #: The component could not read ``secrets.yaml``, so ``options`` went out
    #: unscrubbed.
    secret_scrub_degraded: bool
    #: Whether the first enabled match is loaded, only on a first_enabled read.
    loaded: bool | None


async def fetch_config_entries(
    client: Any,
    *,
    entry_id: str | None = None,
    domain: str | None = None,
    integration_type: str | None = None,
    first_enabled: bool = False,
    include_version: bool = False,
) -> ComponentEntries | None:
    """One ``config_entries`` read. Return ``None`` only for the legacy route.

    Pass ``entry_id`` for the single entry (no rows ⇒ no such entry) or
    ``domain`` to filter the list in Core. Omitting both
    lists all. ``integration_type`` is Core's own type match, as the REST
    list's ``?type=``. With ``first_enabled``, the component keeps the first
    entry Core lists as enabled and not ignored and reports whether it is loaded.
    ``include_version`` adds the version each entry is stored under, for backups.

    The legacy path runs when no component answers or with
    ``legacy_component_fallback`` on. By default an outdated or failing
    component is the tool's error (``component_failed``).
    """
    caps = await get_component_caps(client)
    if not component_supports(caps):
        return None
    query: dict[str, Any] = {}
    if entry_id is not None:
        query["entry_id"] = entry_id
    if domain is not None:
        query["domain"] = domain
    if integration_type is not None:
        query["type_filter"] = [integration_type]
    if first_enabled:
        query["first_enabled"] = True
    if include_version:
        query["include_version"] = True
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            # verify_ssl keys the client pool, so omitting it hands back a
            # DIFFERENT pooled client than the handshake probe used and a
            # self-signed setup fails the read after passing detection.
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        raw = await ws.send_command(WS_CONFIG_ENTRIES, **query)
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        if is_unknown_command(exc):
            invalidate_caps(client)
        else:
            logger.warning("%s failed: %r", WS_CONFIG_ENTRIES, exc)
        component_failed(WS_CONFIG_ENTRIES, f"refused: {exc!r}", exc)
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s connection error: %r", WS_CONFIG_ENTRIES, exc)
        component_failed(WS_CONFIG_ENTRIES, f"not answered: {exc!r}", exc)
        return None
    return _parse_entries(raw, first_enabled=first_enabled)


def _parse_entries(raw: Any, *, first_enabled: bool) -> ComponentEntries | None:
    """Check the component envelope without narrowing Core's entry fields."""
    result = raw.get("result") if isinstance(raw, dict) else None
    if not isinstance(result, dict):
        result = {}
    entries = result.get("entries")
    loaded = result.get("loaded")
    if (
        not isinstance(entries, list)
        or any(not isinstance(row, dict) for row in entries)
        or (first_enabled and (not isinstance(loaded, bool) or len(entries) > 1))
    ):
        logger.debug("%s returned a malformed result", WS_CONFIG_ENTRIES)
        component_failed(WS_CONFIG_ENTRIES, "malformed result")
        return None
    return ComponentEntries(
        rows=list(entries),
        secret_scrub_degraded=result.get("secret_scrub_degraded") is True,
        loaded=loaded,
    )
