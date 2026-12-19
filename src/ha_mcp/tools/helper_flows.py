"""The helper types Home Assistant creates through a config flow, read from Core.

``flow_handlers?type=helper`` lists Core's own helper flows plus custom
integrations of ``integration_type: "helper"`` — the list the HA UI offers under
"Create helper". ``integration/descriptions`` tells Core's own apart from the
custom ones (``core_helper_domains``). Both are cached per client for a few
minutes so a tool call does not pay a round-trip each time; a type missing from
a cached copy is re-read once before it counts as unlisted
(``listed_helper_flows``), so a newly installed helper integration is found.
The storage helper types, which have no flow, come from ``manifest/list``
(``storage_helper_types``).
"""

from __future__ import annotations

import logging
import time
import weakref
from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantAdminRequiredError,
    HomeAssistantAPIError,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .config_helpers.schemas import SIMPLE_HELPER_TYPES
from .helpers import exception_to_structured_error, raise_tool_error

logger = logging.getLogger(__name__)

_TTL_SECONDS = 300.0
_Cache = weakref.WeakKeyDictionary[Any, tuple[float, frozenset[str]]]
_CACHE: _Cache = weakref.WeakKeyDictionary()
_CORE_CACHE: _Cache = weakref.WeakKeyDictionary()


async def fetch_helper_flow_types(client: Any) -> frozenset[str]:
    domains = await client._request(
        "GET", "/config/config_entries/flow_handlers", params={"type": "helper"}
    )
    # _request answers an empty body with {}; an empty set would refuse
    # every flow helper as "not a helper".
    if not isinstance(domains, list):
        raise HomeAssistantConnectionError(
            "flow_handlers returned an unexpected response shape: "
            f"{type(domains).__name__}"
        )
    return frozenset(str(domain) for domain in domains)


async def integration_descriptions(client: Any) -> dict[str, Any]:
    """Core's ``integration/descriptions``, the frontend's integration catalog.

    The command is admin-only, and only a REST 401 latches the client's
    refused-admin-route flag, so the token is checked first: a non-admin
    token is refused here, which is what tells the search to name the token.
    A refusal from Core keeps Core's message and code.
    """
    if await client.token_is_admin() is False:
        raise HomeAssistantAdminRequiredError(
            "integration/descriptions is admin-only in Home Assistant and this "
            "token's user is not an administrator"
        )
    answer = await client.send_websocket_message({"type": "integration/descriptions"})
    if isinstance(answer, dict) and answer.get("success") is False:
        raise HomeAssistantAPIError(
            f"integration/descriptions failed: {answer.get('error')}",
            response_data=answer,
        )
    result = answer.get("result") if isinstance(answer, dict) else None
    if not isinstance(result, dict) or not isinstance(
        (result.get("core") or {}).get("helper"), dict
    ):
        raise HomeAssistantConnectionError(
            "integration/descriptions returned an unexpected response shape: "
            f"{answer!r}"[:300]
        )
    return result


async def storage_helper_types(client: Any) -> tuple[list[str], bool]:
    """The helper types Core may keep a storage list for, from ``manifest/list``:
    its loaded built-in helper integrations. Core answers ``<type>/list`` for the
    storage helpers and ``unknown_command`` for the others. A custom one is left
    out, as the component leaves it out.

    Returns ``(types, failed)``: ``failed`` when Core did not answer, so no
    storage helper type is known."""
    try:
        resp = await client.send_websocket_message({"type": "manifest/list"})
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Could not read the loaded manifests: {e}")
        return [], True
    if not (isinstance(resp, dict) and resp.get("success")):
        logger.debug(f"manifest/list returned non-success: {resp!r}")
        return [], True
    return sorted(
        manifest["domain"]
        for manifest in resp.get("result") or []
        if isinstance(manifest, dict)
        and manifest.get("integration_type") == "helper"
        and manifest.get("is_built_in")
    ), False


async def _fetch_core_helper_domains(client: Any) -> frozenset[str]:
    """Core's own helper flows: the ``core.helper`` domains of
    ``integration/descriptions``."""
    helpers = (await integration_descriptions(client))["core"]["helper"]
    return frozenset(str(domain) for domain in helpers)


def _cached(cache: _Cache, client: Any) -> frozenset[str] | None:
    try:
        cached = cache.get(client)
    except TypeError:
        return None
    if cached is not None and time.monotonic() - cached[0] < _TTL_SECONDS:
        return cached[1]
    return None


async def _read(
    cache: _Cache, fetch: Any, client: Any, *, refresh: bool
) -> frozenset[str]:
    cached = None if refresh else _cached(cache, client)
    if cached is not None:
        return cached
    domains: frozenset[str] = await fetch(client)
    try:
        cache[client] = (time.monotonic(), domains)
    except TypeError:  # a client that cannot be weakly referenced is not cached
        pass
    return domains


async def helper_flow_types(client: Any, *, refresh: bool = False) -> frozenset[str]:
    """The helper types the connected Home Assistant offers as config flows."""
    return await _read(_CACHE, fetch_helper_flow_types, client, refresh=refresh)


async def core_helper_domains(client: Any) -> frozenset[str]:
    """The helper flows that are Home Assistant's own, not a custom integration's."""
    return await _read(_CORE_CACHE, _fetch_core_helper_domains, client, refresh=False)


async def listed_helper_flows(client: Any, name: str) -> frozenset[str]:
    """The helper flow list, re-read once when ``name`` is missing from a cached
    copy (a fresh read is not repeated)."""
    cached = _cached(_CACHE, client)
    if cached is not None and name in cached:
        return cached
    return await helper_flow_types(client, refresh=cached is not None)


async def require_helper_type(client: Any, helper_type: str, *also: str) -> None:
    """Refuse a helper_type that is neither a storage helper, one of ``also``,
    nor a helper flow this Home Assistant lists. A failed read of that list is
    raised as a structured tool error, never as the raw exception."""
    if helper_type in SIMPLE_HELPER_TYPES or helper_type in also:
        return
    try:
        flow_types = await listed_helper_flows(client, helper_type)
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        exception_to_structured_error(
            e,
            context={
                "helper_type": helper_type,
                "operation": "read Home Assistant's helper flow list",
            },
        )
    if helper_type not in flow_types:
        _raise_unknown_helper_type(helper_type, flow_types)


def _raise_unknown_helper_type(
    helper_type: str, flow_types: frozenset[str]
) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Unknown helper_type {helper_type!r}: it is neither a storage helper "
            "nor one of the helper flows this Home Assistant lists.",
            context={"helper_type": helper_type},
            suggestions=[
                "Storage helpers: " + ", ".join(sorted(SIMPLE_HELPER_TYPES)),
                "Helper flows on this instance: " + ", ".join(sorted(flow_types)),
            ],
        )
    )
