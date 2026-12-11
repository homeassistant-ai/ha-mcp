"""Capability gate for the ``ha_mcp_tools`` custom-component WebSocket API.

The custom component (``custom_components/ha_mcp_tools/``, manifest 1.1.0+)
registers in-process WebSocket commands under the ``ha_mcp_tools/`` namespace
that let the server answer read queries (search, config-get, overview, ...)
from HA's live registries in a single round-trip, instead of the multi-fetch
REST/WS pipelines the server uses today.

An external server may meet a component of another release; an outdated
component is not supported. This module reads what the component offers with a
single cached ``ha_mcp_tools/info`` probe per client:

- ``info`` enumerates the ``capabilities`` the running component registered.
  ``component_supports(caps, "<capability>")`` refuses a component that answers
  without the capability a tool needs, telling the user to update it.
- If ``info`` itself is ``unknown_command``, no component answers; caps are
  cached as ``None`` and an app or standalone server takes its path for
  installs without the component (the embedded server raises instead). Any
  other failed ``info`` that Home Assistant answered is an installed
  component that fails: the tool's error.

``read_info`` reads ``info`` fresh for callers that show a field which can
change while the client lives (the bug report's component version and webhook
auth mode); routing and gating keep using the snapshot.

This mirrors the caller-token cache in ``tools_filesystem.py``: weak-keyed by
client so multi-client / OAuth setups each negotiate independently and the
entry self-evicts when a client is garbage-collected.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import weakref
from dataclasses import dataclass, replace
from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantAdminRequiredError,
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ..client.websocket_client import get_websocket_client, websocket_manager
from ..config import get_global_settings, is_embedded_mode
from ..errors import ErrorCode, create_error_response
from .helpers import (
    exception_to_structured_error,
    raise_core_refusal,
    raise_tool_error,
    tool_error_from_response,
)
from .no_component import refuse_in_embedded, taking_no_component_path

logger = logging.getLogger(__name__)

# The WS command every 1.1.0+ component registers; probing it does double duty
# (existence check + capability enumeration — see module docstring).
INFO_COMMAND = "ha_mcp_tools/info"
# The ``result`` of an ``info`` call, as ``read_info`` returns it.
InfoResult = dict[str, Any]

# HA's structured error code for a command no handler is registered for. Routing
# keys off this (via the ``code`` attribute threaded onto
# ``HomeAssistantCommandError``) rather than matching the message text.
UNKNOWN_COMMAND_CODE = "unknown_command"

# The wire-format generation this server speaks. A probe advertising any other
# ``schema_version`` is an outdated component: its caps advertise nothing.
SUPPORTED_SCHEMA_VERSION = 1


# Negative (None) caps entries expire after this many seconds of monotonic
# time, so a component installed / upgraded mid-session is re-probed and
# adopted instead of being pinned to "absent" for the whole process lifetime
# (the cache key is the process-lifetime REST client — see ``_CAPS_CACHE``).
# Valid positive entries never expire on this timer; they hold while the WS
# connection they were probed over is the pool's live one (see
# ``_PROBED_OVER``) and are dropped by ``invalidate_caps`` (a
# supposedly-supported command coming back ``unknown_command``). This
# ABSENT-negative window covers a definitive
# "component responded, no usable surface" verdict (``unknown_command``).
# Inconclusive failures use the short window below.
_NEGATIVE_CACHE_TTL_S = 300.0

# A separate, SHORTER window for inconclusive discovery: transport failures,
# info handler errors, unexpected faults, and malformed replies. Caching these
# briefly avoids repeating a broken probe on every tool call (issue #1813 Phase 2,
# review-5 M8), while allowing strict writers to recover promptly after discovery
# works again. These failures do not establish that a capability is absent.
_TRANSIENT_NEGATIVE_CACHE_TTL_S = 30.0


def monotonic() -> float:
    """Monotonic clock read, isolated so tests can advance it deterministically."""
    return time.monotonic()


@dataclass(frozen=True)
class ComponentCaps:
    """Snapshot of what the running ``ha_mcp_tools`` component can serve.

    ``capabilities`` is the routing gate — the set of ``ha_mcp_tools/*``
    commands the component actually registered. ``schema_version`` guards the
    wire-format generation of those commands (a consumer needing a reshaped
    payload checks ``schema_version >= N``). ``component_version`` and
    ``limits`` are advisory (display / body-size caps). ``timezone`` is the
    instance's ``hass.config.time_zone`` (an additive ``info`` field — ``None``
    on a component too old to report it, or when unset); it is cached here for
    the consumers that localize timestamps (issue #1813 Phase 2), but nothing
    routes on it — capability negotiation, not a timezone floor.
    """

    schema_version: int
    component_version: str
    capabilities: frozenset[str]
    limits: dict[str, Any]
    timezone: str | None = None


# Weak-keyed by client so the negotiated caps self-evict when the client is
# garbage-collected. The key is the process-lifetime REST client, NOT the WS
# connection: an HA restart drops the socket but reuses the same REST client.
# A valid positive entry is re-probed once the connection it came from is gone
# (``_PROBED_OVER``), since the restart may have loaded another component
# version (#2967), and dropped by ``invalidate_caps`` on an
# ``unknown_command``. A ``None`` value is a cached
# *negative* ("probed, no usable WS surface"); absence means "not yet probed".
# A negative carries an expiry in EXACTLY ONE of the two timestamp maps below —
# ``_NEGATIVE_CACHE_TS`` (definitive absent, long) or ``_TRANSIENT_NEGATIVE_TS``
# (inconclusive failure, short) — so a component installed/upgraded mid-session, or one
# that just became reachable again, is eventually re-probed instead of pinned.
_CAPS_CACHE: weakref.WeakKeyDictionary[Any, ComponentCaps | None] = (
    weakref.WeakKeyDictionary()
)
# Monotonic timestamp a definitive ABSENT-negative was stored, keyed by the same
# client. Inconclusive failures never use this window.
_NEGATIVE_CACHE_TS: weakref.WeakKeyDictionary[Any, float] = weakref.WeakKeyDictionary()
# Monotonic timestamp an inconclusive probe failure was stored. Also expires
# malformed snapshots retained for permissive readers. Kept
# separate from ``_NEGATIVE_CACHE_TS`` so the two negative kinds carry different
# TTLs; a client is stamped in at most one of the two at a time (the store helpers
# clear the other).
_TRANSIENT_NEGATIVE_TS: weakref.WeakKeyDictionary[Any, float] = (
    weakref.WeakKeyDictionary()
)
# The pooled WS connection a positive entry was probed over. A Core restart
# closes it and the pool replaces it; the component on the far side may then be
# another version (an app keeps running while the component updates through the
# Marketplace and Core restarts), so the entry is re-probed rather than kept.
_PROBED_OVER: weakref.WeakKeyDictionary[Any, Any] = weakref.WeakKeyDictionary()
# Recorded in place of a connection when a re-probe failed but kept the caps
# that worked: the next check re-probes even if the pool is empty by then.
_CONNECTION_LOST = object()


# Preserve failed discovery separately so write callers can refuse a downgrade
# even when a best-effort read populated the negative cache first. Store only
# text, not exceptions whose traceback would retain clients through weak keys.
@dataclass(frozen=True)
class _ProbeFailure:
    """Why a client's last ``info`` probe gave no usable caps. ``answered``:
    Home Assistant answered the probe, so a component is installed and failing;
    otherwise Home Assistant was not reached and nothing says one is installed."""

    message: str
    answered: bool = False


_PROBE_FAILURES: weakref.WeakKeyDictionary[Any, _ProbeFailure] = (
    weakref.WeakKeyDictionary()
)
# The latest probe was refused as unauthorized. Kept beside the failure text so
# a fire tool can stop before sending with the same rejected token; read callers
# keep treating the probe as best-effort.
_PROBE_AUTH_REJECTED: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()
_HANDSHAKE = "The ha_mcp_tools component handshake"
_FIX_THE_COMPONENT = (
    "Update the ha_mcp_tools component via the Marketplace, or reload its "
    "HA-MCP Server entry, and restart Home Assistant."
)


def component_probe_auth_kind(client: Any) -> str | None:
    """``permission`` or ``token`` for the latest probe rejection, else None."""
    return _PROBE_AUTH_REJECTED.get(_per_user(client))


_CAPS_LOCKS: weakref.WeakKeyDictionary[Any, asyncio.Lock] = weakref.WeakKeyDictionary()


class ComponentDiscoveryError(RuntimeError):
    """Discovery failed without establishing which component commands are usable."""


def _checked_caps(
    client: Any,
    caps: ComponentCaps | None,
    strict: bool,
    *,
    cause: Exception | None = None,
) -> ComponentCaps | None:
    """Keep read fallbacks while exposing failed discovery to write callers.

    ``cause`` is the exception that failed this call's own probe; a strict caller
    gets it as ``__cause__``. A failure cached by an earlier call gets no cause:
    each OAuth user's caps are keyed on their own client (``_per_user``).
    """
    if strict and (failure := _PROBE_FAILURES.get(client)):
        raise ComponentDiscoveryError(failure.message) from cause
    return caps


def _get_caps_lock(client: Any) -> asyncio.Lock:
    """Per-client lock so concurrent first-callers probe ``info`` exactly once."""
    lock = _CAPS_LOCKS.get(client)
    if lock is None:
        lock = asyncio.Lock()
        _CAPS_LOCKS[client] = lock
    return lock


def _per_user(client: Any) -> Any:
    """The client the caller's requests run on, which every cache here keys on.

    The OAuth proxy is one object whose token changes per request; it names
    the requesting user's own client, so one user's probe (an unauthorized one
    from a non-admin included) never stands in for another's.
    """
    current_client = getattr(type(client), "current_client", None)
    return client.current_client() if current_client is not None else client


def _probed_connection_current(client: Any) -> bool:
    """False once the connection a positive entry came from closed or was replaced.

    Reads the pool without connecting. An empty pool slot (a loop change
    cleared it) says nothing about the component, so the entry holds until a
    connection exists to compare, unless a failed re-probe marked the
    connection lost.
    """
    probed = _PROBED_OVER.get(client)
    if probed is None:
        return True
    if probed is _CONNECTION_LOST:
        return False
    current = websocket_manager.pooled_client(
        url=client.base_url,
        token=client.token,
        verify_ssl=getattr(client, "verify_ssl", None),
    )
    if current is None:
        return True
    return bool(current.is_connected) and current is probed


def _live_cache_entry(client: Any) -> tuple[bool, ComponentCaps | None]:
    """Return ``(hit, caps)`` for a still-valid cache entry, else ``(False, None)``.

    A valid positive entry is a hit while the connection it was probed over
    is the pool's live one. Malformed replies
    retained for permissive readers expire like transient failures. A negative (``None``)
    entry is a hit only within its window of when it was stored (monotonic clock):
    ``_NEGATIVE_CACHE_TTL_S`` for a definitive absent-negative, the shorter
    ``_TRANSIENT_NEGATIVE_CACHE_TTL_S`` for an inconclusive failure. Once the
    relevant window lapses it reports a miss so the caller re-probes and can adopt a
    component that appeared — or became reachable — mid-session.
    """
    if client not in _CAPS_CACHE:
        return False, None
    cached = _CAPS_CACHE[client]
    if cached is not None and client not in _PROBE_FAILURES:
        if _probed_connection_current(client):
            return True, cached
        return False, None
    now = monotonic()
    stored_at = _NEGATIVE_CACHE_TS.get(client)
    if stored_at is not None and (now - stored_at) < _NEGATIVE_CACHE_TTL_S:
        return True, cached
    transient_at = _TRANSIENT_NEGATIVE_TS.get(client)
    if (
        transient_at is not None
        and (now - transient_at) < _TRANSIENT_NEGATIVE_CACHE_TTL_S
    ):
        return True, cached
    return False, None


def _store_caps(client: Any, caps: ComponentCaps | None) -> None:
    """Cache a positive result or a definitive ABSENT-negative for ``client``.

    A ``None`` here is the long-window absent-negative (``info`` responded
    ``unknown_command``). Clears any prior
    transient-negative stamp so a client never carries both negative kinds.
    """
    _PROBE_FAILURES.pop(client, None)
    _PROBE_AUTH_REJECTED.pop(client, None)
    _CAPS_CACHE[client] = caps
    _TRANSIENT_NEGATIVE_TS.pop(client, None)
    if caps is None:
        _NEGATIVE_CACHE_TS[client] = monotonic()
    else:
        _NEGATIVE_CACHE_TS.pop(client, None)


def _auth_rejection_kind(exc: Exception) -> str | None:
    """Classify a probe failure as a permission refusal or a token rejection."""
    if isinstance(exc, HomeAssistantAdminRequiredError):
        return "permission"
    if isinstance(exc, HomeAssistantCommandError):
        return "permission" if getattr(exc, "code", None) == "unauthorized" else None
    if isinstance(exc, HomeAssistantAuthError) or isinstance(
        exc.__cause__, HomeAssistantAuthError
    ):
        return "token"
    return None


def _store_probe_failure(
    client: Any, exc: Exception, message: str, *, answered: bool
) -> None:
    """Cache an inconclusive probe and remember an auth rejection."""
    _store_transient_negative(client)
    kind = _auth_rejection_kind(exc)
    if kind:
        _PROBE_AUTH_REJECTED[client] = kind
    _PROBE_FAILURES[client] = _ProbeFailure(message, answered)


def _store_transient_negative(client: Any, caps: ComponentCaps | None = None) -> None:
    """Cache an inconclusive probe for the short recovery window.

    Read callers get the component's failure when Home Assistant answered the
    probe, their no-component route when it was not reached, or a permissively
    parsed snapshot.
    Strict writers reject the accompanying probe failure until the next probe
    succeeds. Preserve parsed capabilities from malformed replies for readers,
    while expiring them on the same short timer as failed probes. Clear any
    prior absent-negative stamp so a client never carries both cache windows.
    """
    _CAPS_CACHE[client] = caps
    _NEGATIVE_CACHE_TS.pop(client, None)
    _TRANSIENT_NEGATIVE_TS[client] = monotonic()


def _parse_caps(response: Any) -> ComponentCaps | None:
    """Map an ``ha_mcp_tools/info`` response into ``ComponentCaps``.

    Parse permissively for existing read callers. A missing result returns
    ``None``; strict callers separately reject malformed discovery.
    """
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict):
        return None
    raw_caps = result.get("capabilities")
    capabilities = (
        frozenset(c for c in raw_caps if isinstance(c, str))
        if isinstance(raw_caps, list)
        else frozenset()
    )
    raw_limits = result.get("limits")
    try:
        schema_version = int(result.get("schema_version", 0) or 0)
    except TypeError, ValueError:
        schema_version = 0
    raw_timezone = result.get("timezone")
    return ComponentCaps(
        schema_version=schema_version,
        component_version=str(result.get("component_version", "")),
        capabilities=capabilities,
        limits=raw_limits if isinstance(raw_limits, dict) else {},
        # Additive info field: a component too old to report it (or an unset
        # time_zone) leaves this None; a non-string value is ignored likewise.
        timezone=raw_timezone if isinstance(raw_timezone, str) else None,
    )


async def _entry_set_up(client: Any) -> bool:
    """Whether Core holds an enabled ``ha_mcp_tools`` config entry: the
    component is installed, whether or not its commands answer. A Core
    without the config-entries API (404) has none; any other failure of the
    read raises, since it shows neither."""
    try:
        entries = await client.list_config_entries(domain="ha_mcp_tools")
    except HomeAssistantAPIError as exc:
        if exc.status_code != 404:
            raise
        return False
    return any(not entry.get("disabled_by") for entry in entries)


def _after_failed_probe(
    client: Any,
    exc: Exception,
    working: ComponentCaps | None,
    strict: bool,
    *,
    installed: bool,
) -> ComponentCaps | None:
    """Cache what a failed ``info`` probe establishes and answer its caller."""
    if is_unknown_command(exc):
        if not installed:
            _store_caps(client, None)
        else:
            # An installed component that does not answer is an error, never
            # the no-component route; the short window finds it once it does.
            _store_transient_negative(client)
            _PROBE_FAILURES[client] = _ProbeFailure(
                f"{INFO_COMMAND} is not registered, although Home Assistant "
                f"has the component's config entry. {_FIX_THE_COMPONENT}",
                answered=True,
            )
        return _checked_caps(client, None, strict, cause=exc)
    if working is not None:
        _PROBED_OVER[client] = _CONNECTION_LOST
        return working
    if isinstance(exc, HomeAssistantCommandError):
        message = f"{INFO_COMMAND} failed: {exc}"
        if _auth_rejection_kind(exc) is None:
            message += f". {_FIX_THE_COMPONENT}"
    elif isinstance(exc, HomeAssistantConnectionError | HomeAssistantCommandTimeout):
        logger.debug("%s probe skipped: WS unavailable", INFO_COMMAND, exc_info=exc)
        message = f"{INFO_COMMAND} probe could not reach Home Assistant"
    else:
        # Read callers retain best-effort fallback; strict write callers
        # must not confuse an unexpected fault with capability absence.
        logger.debug("%s probe failed unexpectedly", INFO_COMMAND, exc_info=exc)
        message = f"{INFO_COMMAND} probe failed unexpectedly"
    _store_probe_failure(
        client, exc, message, answered=isinstance(exc, HomeAssistantCommandError)
    )
    return _checked_caps(client, None, strict, cause=exc)


def component_unanswered(what: str, reason: str) -> None:
    """The caller's cue to take its no-component path when no component
    answers at all: entering that path, as ``taking_no_component_path`` marks
    it. The embedded server runs inside the component and raises instead."""
    if is_embedded_mode():
        refuse_in_embedded(what, reason)
    taking_no_component_path(what)


def _fallback_allowed() -> bool:
    """``legacy_component_fallback``: an outdated or failing component takes
    the no-component route. Never in the embedded server."""
    return not is_embedded_mode() and get_global_settings().legacy_component_fallback


_OUTDATED_WARNED: set[str] = set()


def _warn_of_fallback(what: str, reason: str) -> None:
    """Log that ``legacy_component_fallback`` hid an outdated or failing
    component; the sites that call for the fallback log nothing themselves."""
    logger.warning(
        "legacy_component_fallback is on: %s (%s) takes the route for "
        "installations without the component. Update or fix the component.",
        what,
        reason,
    )


# Right after a Home Assistant restart Core answers before it has set the
# component up, so an external server briefly sees it fail or lack commands.
_RESTARTED = (
    "If Home Assistant started less than 30 seconds ago, try again: it may "
    "still be setting the component up."
)


def _noting_restart(raised: ToolError) -> ToolError:
    """``raised`` with the restart note as its first suggestion, on an external
    server; the embedded server starts with Home Assistant. Not in the
    message: a warning on a saved write quotes the message, and must not
    invite a retry."""
    if is_embedded_mode():
        return raised
    try:
        body = json.loads(str(raised))
    except ValueError:
        return raised
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return raised
    earlier = error.get("suggestions") or (
        [error["suggestion"]] if error.get("suggestion") else []
    )
    error["suggestions"] = [_RESTARTED, *earlier]
    error["suggestion"] = _RESTARTED
    return tool_error_from_response(body)


def component_outdated(capability: str) -> None:
    """The component answers without ``capability``: an error telling the user
    to update it, or, under ``legacy_component_fallback``, the caller's cue to
    take its no-component path."""
    if _fallback_allowed():
        if capability not in _OUTDATED_WARNED:  # once: every call repeats it
            _OUTDATED_WARNED.add(capability)
            _warn_of_fallback(capability, "the component does not offer it")
        taking_no_component_path(f"capability {capability}")
        return
    try:
        raise_tool_error(
            create_error_response(
                ErrorCode.COMPONENT_OUTDATED,
                f"The installed ha_mcp_tools component does not offer "
                f"{capability}. Update it {COMPONENT_VIA_MARKETPLACE}",
                context={"capability": capability},
            )
        )
    except ToolError as raised:
        raise _noting_restart(raised) from None


def component_failed(
    what: str, reason: str, error: BaseException | dict[str, Any] | None = None
) -> None:
    """The installed component failed ``what``: the component's own error
    (``error``, a raised exception or an error reply), or, under
    ``legacy_component_fallback``, the caller's cue to take its no-component
    path. A command Core does not know is an outdated component."""
    code = (
        error.get("error_code")
        if isinstance(error, dict)
        else getattr(error, "code", None)
    )
    if code == UNKNOWN_COMMAND_CODE:
        component_outdated(what)
        return
    if _fallback_allowed():
        _warn_of_fallback(what, reason)
        taking_no_component_path(what)
        return
    try:
        if isinstance(error, dict):
            raise_core_refusal(what, error, {"component_path": what})
        if isinstance(error, Exception):
            exception_to_structured_error(error, context={"component_path": what})
        raise_tool_error(
            create_error_response(
                ErrorCode.COMPONENT_COMMAND_FAILED,
                f"{what} failed: {reason}",
                context={"component_path": what},
            )
        )
    except ToolError as raised:
        raise _noting_restart(raised) from None


def _raise_not_an_administrator() -> NoReturn:
    """The component answered the handshake by refusing this token's user: it
    is installed and serves administrators only, so no other route is tried.
    (A token Home Assistant rejects reaches no component: each tool reports
    that from its own request.)"""
    exception_to_structured_error(
        HomeAssistantAdminRequiredError(
            "The ha_mcp_tools component serves administrators only and this "
            "token's user is not an administrator"
        ),
        context={"component_path": INFO_COMMAND},
        suggestions=["Check the Home Assistant token"],
    )


async def get_component_caps(
    client: Any, *, strict: bool = False
) -> ComponentCaps | None:
    """The component's capabilities; ``None`` (raised in the embedded server,
    see :func:`component_unanswered`) when no usable component answered. With
    ``strict`` a failed probe raises ``ComponentDiscoveryError`` on every server
    (details in ``_probe_component_caps``)."""
    caps = await _probe_component_caps(client, strict=strict)
    if caps is None:
        # A handshake Home Assistant answered with anything but "unknown
        # command" is an installed component that fails: an error, and no
        # reason to take the routes for installations without the component.
        if component_probe_auth_kind(client) == "permission":
            _raise_not_an_administrator()
        failure = _PROBE_FAILURES.get(_per_user(client))
        if failure and failure.answered:
            component_failed(_HANDSHAKE, failure.message)
        else:
            component_unanswered(
                INFO_COMMAND,
                failure.message if failure else "Home Assistant does not know it",
            )
    return caps


async def _probe_component_caps(
    client: Any, *, strict: bool = False
) -> ComponentCaps | None:
    """Return the cached (or freshly probed) capabilities of the component.

    One ``ha_mcp_tools/info`` probe per client, cached; usable caps are
    probed again once the pooled WS connection they came from was replaced,
    since the Core restart behind that may have loaded another component.
    ``None`` means "no usable component WS surface":
    :func:`get_component_caps` says whether that is no component or a failing
    one.

    With ``strict=True``, failed or malformed discovery raises
    ``ComponentDiscoveryError``, including failures cached by earlier read tools.
    When this call's own probe failed, its exception is the ``__cause__``.
    A definitive unknown command permits the no-component path. The default
    retains best-effort read behavior. Inconclusive failures expire after 30
    seconds for both readers and writers.

    Cache-on-failure semantics follow the error taxonomy. A re-probe of caps
    that worked keeps them on any failure but ``unknown_command`` and caches
    nothing, so the next call probes again:

    - ``HomeAssistantCommandError`` with ``unknown_command``: Core's config
      entries say whether the component is installed (``_entry_set_up``).
      With an enabled entry it is installed and not answering: an error, for
      the short window. With none it is absent: cache ``None`` with an
      expiry. The negative is re-probed after ``_NEGATIVE_CACHE_TTL_S`` so a
      component installed mid-session (the REST client — the cache key — is
      not recreated on an HA restart) is eventually adopted instead of pinned
      absent.
    - ``HomeAssistantConnectionError`` / ``HomeAssistantCommandTimeout`` (WS
      down or slow, including the failed-connect raise from
      ``WebSocketManager``): cache a SHORT transient
      negative (``_TRANSIENT_NEGATIVE_CACHE_TTL_S``) so repeated calls on a
      WS-broken install skip the slow connect, then re-probe once the window
      lapses (self-healing). Nothing shows a component is installed, so read
      tools take their no-component route meanwhile; strict writers refuse the
      edit.
    - No credentials on the client (a bare test double with no ``base_url`` /
      ``token``): nothing to probe; return ``None`` without caching.
    - Other command errors, malformed replies, or unexpected exceptions: cache
      for the same short transient window. None establishes capability absence;
      strict writers refuse the edit until a subsequent probe succeeds.

    A probe whose ``schema_version`` is not ``SUPPORTED_SCHEMA_VERSION`` is an
    outdated component: its caps advertise nothing, so every capability check
    refuses it.
    """
    client = _per_user(client)
    hit, caps = _live_cache_entry(client)
    if hit:
        return _checked_caps(client, caps, strict)

    async with _get_caps_lock(client):
        hit, caps = _live_cache_entry(client)
        if hit:
            return _checked_caps(client, caps, strict)

        base_url = getattr(client, "base_url", None)
        token = getattr(client, "token", None)
        if not base_url or not token:
            # Not a credentialed HA client — no WS connection to negotiate over.
            return None
        # Thread verify_ssl so a verify_ssl=False client keys (and can establish)
        # its own pooled connection rather than failing the probe or colliding with
        # a default-verification entry — otherwise EVERY component capability is
        # silently unreachable on an HTTPS + verify_ssl=False install. ``None`` is
        # the pool's settings default, so a client without the attr is unchanged.
        verify_ssl = getattr(client, "verify_ssl", None)
        # A re-probe of caps that worked (their connection was replaced) that
        # fails without saying the component is gone keeps them: right after a
        # Core restart it can run before Core answers, and a cached failure
        # would refuse strict callers for its window once Core is back.
        working = None if client in _PROBE_FAILURES else _CAPS_CACHE.get(client)
        # This probe alone decides the auth marker; never carry a stale one.
        _PROBE_AUTH_REJECTED.pop(client, None)

        try:
            ws = await get_websocket_client(
                url=base_url, token=token, verify_ssl=verify_ssl
            )
            response = await ws.send_command(INFO_COMMAND)
        except Exception as exc:  # noqa: BLE001 - classified and logged below
            installed = False
            if is_unknown_command(exc):
                try:
                    installed = await _entry_set_up(client)
                except Exception as unread:  # noqa: BLE001 - classified below
                    exc = unread
            return _after_failed_probe(
                client, exc, working, strict, installed=installed
            )

        caps = _parse_caps(response)
        if caps is not None and caps.schema_version != SUPPORTED_SCHEMA_VERSION:
            logger.warning(
                "ha_mcp_tools component schema_version %s unsupported "
                "(server supports %s); routing no commands through the component",
                caps.schema_version,
                SUPPORTED_SCHEMA_VERSION,
            )
            # Another generation is outdated: every capability check refuses
            # it. No schema_version (parsed as 0) is a malformed reply.
            if caps.schema_version > 0:
                caps = replace(caps, capabilities=frozenset())
            else:
                caps = None
        _store_caps(client, caps)
        _PROBED_OVER[client] = ws
        result = response.get("result") if isinstance(response, dict) else None
        if (
            not isinstance(response, dict)
            or response.get("success") is not True
            or not isinstance(result, dict)
            or type(result.get("schema_version")) is not int
            or result["schema_version"] < 1
            or not isinstance(result.get("capabilities"), list)
            or not all(isinstance(cap, str) for cap in result["capabilities"])
        ):
            # Keep permissive parsing for existing read callers, but expire
            # malformed positive snapshots too so strict callers can recover.
            _store_transient_negative(client, caps)
            _PROBE_FAILURES[client] = _ProbeFailure(
                f"Malformed {INFO_COMMAND} response. {_FIX_THE_COMPONENT}",
                answered=True,
            )
        return _checked_caps(client, caps, strict)


# Every capability the component advertises at this server's release. The
# server and the component ship together, so a component that lacks one of
# them is outdated, whichever capability a call asks for: no tool keeps a
# branch for an older component. A unit test holds this equal to the
# component's own list.
REQUIRED_CAPABILITIES = frozenset(
    {
        "app_details",
        "app_ingress",
        "app_ingress_frames",
        "automation_config",
        "blueprint_consumers",
        "blueprint_domains",
        "blueprint_get",
        "blueprint_text",
        "blueprint_validate",
        "blueprint_yaml",
        "bulk_call_service",
        "call_event",
        "call_service",
        "config_entries",
        "config_entries_subentry_data",
        "config_entries_type_filter",
        "config_entry_health",
        "config_file_items",
        "config_keys",
        "config_references",
        "core_contract",
        "core_log_records",
        "core_log_window",
        "dashboard_cards",
        "dashboard_edit",
        "dashboards",
        "dashboards_doc_search",
        "dashboards_docs",
        "device_get",
        "device_list",
        "device_registry_child_semantics",
        "energy_suggestions",
        "entity_aliases",
        "entity_composed_name",
        "entity_enrich",
        "entity_enrich_full_name",
        "entity_entry",
        "entity_lookup",
        "entity_lookup_loaded",
        "entity_restore",
        "exposure",
        "exposure_full_name",
        "fault_log",
        "flow_outline",
        "flow_step",
        "helper_item",
        "helper_schemas",
        "helper_write",
        "helpers_list",
        "helpers_named",
        "history_page",
        "integration_commands",
        "integration_commands_all",
        "llm_tools",
        "loaded_config",
        "log_time_window",
        "logbook_events",
        "logbook_scoped_pages",
        "oauth_callbacks",
        "overview",
        "read_file_line_endings",
        "recorder_status",
        "reference_data",
        "reference_data_targets",
        "registries",
        "registry_fields",
        "registry_lookup",
        "registry_name_search",
        "scene_ignored_domains",
        "script_lookup",
        "search",
        "search_disabled_entities",
        "search_editor_bodies",
        "search_entity_membership",
        "search_entry_references",
        "search_unified",
        "search_visibility",
        "search_visibility_allowlist_authorization",
        "search_visibility_enforce",
        "server_entry",
        "server_entry_install_pending",
        "server_entry_update",
        "services_list",
        "states",
        "supervisor_log",
        "system_log_entries",
        "system_snapshot",
        "template_diagnose",
        "todo_item",
        "trace_context",
        "update_entities",
    }
)


def component_supports(caps: ComponentCaps | None, capability: str) -> bool:
    """True when the component is current and advertises ``capability``;
    False when no component answered (raised in the embedded server). A
    component that answers without it, or without any capability this server
    relies on, is outdated: :func:`component_outdated` raises, or with
    ``legacy_component_fallback`` on this returns False."""
    if caps is None:
        component_unanswered(f"capability {capability}", "no component answered")
        return False
    missing = (REQUIRED_CAPABILITIES | {capability}) - caps.capabilities
    if missing:
        component_outdated(capability if capability in missing else min(missing))
        return False
    return True


def is_unknown_command(exc: Exception) -> bool:
    """Return True when ``exc`` is HA's ``unknown_command`` rejection.

    Keys off the structured ``code`` threaded onto ``HomeAssistantCommandError``
    (never the message text), so a downgraded component that drops a command
    is told apart from one that fails it.
    """
    return getattr(exc, "code", None) == UNKNOWN_COMMAND_CODE


def invalidate_caps(client: Any) -> None:
    """Drop the cached caps so the next call re-probes ``ha_mcp_tools/info``.

    Called when a command believed to be supported comes back
    ``unknown_command`` (e.g. the component was downgraded mid-session), so the
    stale positive doesn't keep routing to a dead command.
    """
    client = _per_user(client)
    _PROBE_FAILURES.pop(client, None)
    _PROBE_AUTH_REJECTED.pop(client, None)
    _CAPS_CACHE.pop(client, None)
    _PROBED_OVER.pop(client, None)
    _NEGATIVE_CACHE_TS.pop(client, None)
    _TRANSIENT_NEGATIVE_TS.pop(client, None)


async def read_info(client: Any) -> InfoResult | None:
    """The ``result`` of a fresh ``ha_mcp_tools/info`` call (#2584).

    For callers that show a field which can change while the client lives:
    the bug report's component version and webhook auth mode. Routing and
    gating keep the ``get_component_caps`` snapshot, which holds until its
    WebSocket connection is replaced, while an options change alters the mode
    without one. Only a component whose ``info`` the snapshot accepted is asked. The
    call goes to ``send_command`` on the pooled WebSocket directly, as the
    probe does, bypassing ``send_websocket_message``'s ERROR log (a report
    quotes its log sections); an ``unknown_command`` drops the snapshot so the
    next caller re-probes. None in that case and on any failure.
    """
    if await _probe_component_caps(client) is None:
        return None
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        response = await ws.send_command(INFO_COMMAND)
    except Exception as e:  # noqa: BLE001
        if is_unknown_command(e):
            invalidate_caps(client)
        logger.info("Fresh %s read failed: %s (%s)", INFO_COMMAND, e, type(e).__name__)
        return None
    result = response.get("result") if isinstance(response, dict) else None
    return result if isinstance(result, dict) else None


async def read_component_version(client: Any, info: InfoResult | None) -> str | None:
    """The component version for a report: from ``info``, else the snapshot's.

    ``info`` is a ``read_info`` result. When that read failed, the snapshot
    still shows the component is installed. After an ``unknown_command``,
    ``read_info`` has dropped the snapshot, so the re-probe normally finds no
    ``info`` either and the result is None. ``""`` when the component reports no
    version; None only when there is no usable ``info``.
    """
    if info is not None:
        return str(info.get("component_version") or "")
    caps = await _probe_component_caps(client)
    return caps.component_version if caps is not None else None


def webhook_auth(info: InfoResult | None) -> str | None:
    """The server entry's webhook auth mode from a ``read_info`` result.

    Python None, not the ``"none"`` mode: without ``info``, or when its
    ``webhook_auth`` is missing (an older component) or not a string. The
    component sends None without a running in-process server.
    """
    auth = info.get("webhook_auth") if info else None
    return auth if isinstance(auth, str) else None


COMPONENT_VIA_MARKETPLACE = "via the Marketplace and restart Home Assistant."
# Said wherever a response is poorer for want of a component command.
COMPONENT_INSTALL_HINT = (
    f"Install or update the ha_mcp_tools component {COMPONENT_VIA_MARKETPLACE}"
)


# Said where a state's last_reported comes from REST rather than the component.
REST_LAST_REPORTED_WARNING = (
    "last_reported comes from Home Assistant's REST API, which can keep an "
    "older time while an entity reports an unchanged state "
    "(home-assistant/core#181392); the ha_mcp_tools component serves the live "
    f"value. {COMPONENT_INSTALL_HINT}"
)


def component_unusable_warning(caps: ComponentCaps | None, without: str) -> str:
    """Why a read came without the component's part, and how to get it.

    ``caps`` is None when no component answered (install it); otherwise the
    component is outdated or failed its command, and ``legacy_component_fallback``
    sent the read on without it (update it).
    """
    if caps is None:
        return (
            f"No ha_mcp_tools component answered, so {without}. "
            f"Install it {COMPONENT_VIA_MARKETPLACE}"
        )
    return (
        f"The ha_mcp_tools component is outdated or failed its command, so "
        f"{without}. Update it {COMPONENT_VIA_MARKETPLACE}"
    )


def component_unasked_warning(exc: Exception, without: str) -> str:
    """A read that could not ask the component whether it serves its part."""
    return f"The ha_mcp_tools component could not be asked ({exc}), so {without}."


async def component_serves(client: Any, capability: str) -> bool:
    """Whether the installed component advertises ``capability``."""
    return component_supports(await get_component_caps(client), capability)


async def ask_component(
    client: Any, command: str, **params: Any
) -> dict[str, Any] | None:
    """The component's reply to ``ha_mcp_tools/<command>``, a command whose
    capability has its name. ``None`` when no component answers: the caller
    then works from Core's own commands. A command not sent, refused or
    answered without a result is :func:`component_failed`."""
    if not await component_serves(client, command):
        return None
    name = f"ha_mcp_tools/{command}"
    try:
        reply = await client.send_websocket_message({"type": name, **params})
    except HomeAssistantCommandNotSent as exc:
        component_failed(name, f"not sent: {exc}", exc)
        return None
    if not reply.get("success"):
        if reply.get("error_code") == UNKNOWN_COMMAND_CODE:
            invalidate_caps(client)
        component_failed(name, f"refused: {reply.get('error')}", reply)
        return None
    result = reply.get("result")
    if isinstance(result, dict):
        return result
    component_failed(name, "answered without a result")
    return None
