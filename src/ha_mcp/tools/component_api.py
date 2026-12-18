"""Route component commands on the capabilities Home Assistant advertises.

Only an unknown info command and no enabled entry establish absence. A
registered entry can precede its commands during startup. A command refusal
after discovery is a Home Assistant error, not a version check.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from dataclasses import dataclass
from typing import Any, NoReturn

from ..client.rest_client import (
    NON_ADMIN_TOKEN_WARNING,
    HomeAssistantAdminRequiredError,
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..client.websocket_client import get_websocket_client, websocket_manager
from ..config import get_global_settings, is_embedded_mode
from ..errors import ErrorCode, create_error_response
from .component_advice import (
    COMPONENT_VIA_MARKETPLACE,
    failed_component_remedies,
)
from .helpers import (
    exception_to_structured_error,
    raise_core_refusal,
    raise_tool_error,
    ws_failure_code,
)
from .no_component import refuse_in_embedded, taking_no_component_path

logger = logging.getLogger(__name__)

# The WS command every 1.1.0+ component registers; probing it both checks
# existence and lists the capabilities.
INFO_COMMAND = "ha_mcp_tools/info"

# HA's structured error code for a command no handler is registered for. Routing
# keys off this (via the ``code`` attribute threaded onto
# ``HomeAssistantCommandError``) rather than matching the message text.
UNKNOWN_COMMAND_CODE = "unknown_command"

# A different wire format cannot establish which capabilities are missing.
SUPPORTED_SCHEMA_VERSION = 1


# Revisit an absent installation periodically. Never cache startup: commands
# Core registers later answer on connections that are already open.
_NEGATIVE_CACHE_TTL_S = 300.0
_TRANSIENT_NEGATIVE_CACHE_TTL_S = 30.0
_ENTRY_ERRORS = {
    ErrorCode.COMPONENT_STARTING: (
        "Home Assistant is still starting the ha_mcp_tools component.",
        "If Home Assistant recently restarted, try again within 60 seconds.",
    ),
    ErrorCode.COMPONENT_SETUP_FAILED: (
        "Home Assistant could not set up the ha_mcp_tools component.",
        "Check Settings > System > Repairs and the Home Assistant setup log.",
    ),
    ErrorCode.COMPONENT_NOT_LOADED: (
        (
            "Home Assistant is running in safe or recovery mode, which loads "
            "no custom integrations, ha_mcp_tools included."
        ),
        (
            "Restart Home Assistant normally; in recovery mode, fix the "
            "configuration error it reports first."
        ),
    ),
}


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

    @property
    def missing(self) -> frozenset[str]:
        """Required capabilities missing from this handshake."""
        return REQUIRED_CAPABILITIES - self.capabilities


@dataclass(frozen=True)
class _Probe:
    """One discovery result per OAuth user. Never cache exception tracebacks."""

    caps: ComponentCaps | None = None
    connection: Any = None
    expires: float | None = None
    problem: str | None = None
    refusal: dict[str, Any] | None = None
    auth: str | None = None
    entry_error: ErrorCode | None = None
    transport_error: Exception | None = None


_PROBES: weakref.WeakKeyDictionary[Any, _Probe] = weakref.WeakKeyDictionary()
_CAPS_LOCKS: weakref.WeakKeyDictionary[Any, asyncio.Lock] = weakref.WeakKeyDictionary()


def component_probe_auth_kind(client: Any) -> str | None:
    """The latest permission or token rejection, for callers avoiding a retry."""
    probe = _PROBES.get(_per_user(client))
    return probe.auth if probe else None


class ComponentDiscoveryError(RuntimeError):
    """A strict caller could not establish which commands are usable."""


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


def _cached(client: Any) -> _Probe | None:
    """A Core restart can change the installed version under a running server."""
    probe = _PROBES.get(client)
    # An enabled entry rules out a first REST-only connection. Recheck
    # registration on every call, even on the same socket.
    if probe is None or probe.entry_error:
        return None
    if probe.expires is not None and monotonic() >= probe.expires:
        return None
    if probe.connection is None:
        return probe
    current = websocket_manager.pooled_client(
        url=client.base_url,
        token=client.token,
        verify_ssl=getattr(client, "verify_ssl", None),
    )
    if current is probe.connection and current is not None and current.is_connected:
        return probe
    return None


def component_absent(client: Any) -> bool:
    """Whether discovery on this connection confirmed there is no component."""
    probe = _cached(_per_user(client))
    return probe is not None and probe.connection is not None and probe.caps is None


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


def _parse_caps(response: Any) -> ComponentCaps | None:
    """Malformed data must never be mistaken for a missing capability."""
    if not isinstance(response, dict) or response.get("success") is not True:
        return None
    result = response.get("result")
    if not isinstance(result, dict):
        return None
    schema = result.get("schema_version")
    capabilities = result.get("capabilities")
    if (
        type(schema) is not int
        or schema < 1
        or not isinstance(capabilities, list)
        or not all(isinstance(cap, str) and cap.strip() for cap in capabilities)
    ):
        return None
    if schema != SUPPORTED_SCHEMA_VERSION:
        logger.warning(
            "Unsupported ha_mcp_tools schema_version %s (server supports %s)",
            schema,
            SUPPORTED_SCHEMA_VERSION,
        )
        return None
    limits = result.get("limits")
    timezone = result.get("timezone")
    return ComponentCaps(
        schema_version=schema,
        component_version=str(result.get("component_version", "")),
        capabilities=frozenset(capabilities),
        limits=limits if isinstance(limits, dict) else {},
        timezone=timezone if isinstance(timezone, str) else None,
    )


async def _enabled_states(client: Any) -> list[Any]:
    """The states of the enabled ``ha_mcp_tools`` config entries.

    A Core without the config-entries API (404) has none. Any other failure
    of the read raises, since it shows neither."""
    try:
        entries = await client.list_config_entries(domain="ha_mcp_tools")
    except HomeAssistantAPIError as exc:
        if exc.status_code != 404:
            raise
        return []
    return [entry.get("state") for entry in entries if not entry.get("disabled_by")]


async def _entry_error(client: Any) -> ErrorCode | None:
    """An enabled ``ha_mcp_tools`` config entry rules out absence."""
    states = await _enabled_states(client)
    if not states:
        return None
    if all(state in ("setup_error", "migration_error") for state in states):
        return ErrorCode.COMPONENT_SETUP_FAILED
    config = await client.get_config()
    if config.get("safe_mode") or config.get("recovery_mode"):
        return ErrorCode.COMPONENT_NOT_LOADED
    # Core finished starting without reaching an entry: the integration itself
    # failed (an import or a dependency), and Core does not retry that. Setup
    # can finish between the two reads above, so the entries are read again.
    if (
        config.get("state") == "RUNNING"
        and set(states) == {"not_loaded"}
        and set(await _enabled_states(client)) == {"not_loaded"}
    ):
        return ErrorCode.COMPONENT_SETUP_FAILED
    return ErrorCode.COMPONENT_STARTING


async def _discover(client: Any, *, strict: bool) -> _Probe:
    """Only an unregistered info command needs an entry lookup."""
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            verify_ssl=getattr(client, "verify_ssl", None),
        )
    except HomeAssistantConnectionError as exc:
        # Keep the existing REST-only route for clients without a WebSocket.
        # A command lost on an open socket, a refused token or a reconnect
        # after a successful handshake must never turn into a first REST call.
        # The embedded server has no such route and reports the failure.
        if (
            strict
            or client in _PROBES
            or is_embedded_mode()
            or _auth_rejection_kind(exc)
        ):
            raise
        return _Probe()
    try:
        response = await ws.send_command(INFO_COMMAND)
    except HomeAssistantCommandError as exc:
        if not is_unknown_command(exc):
            raise
        if problem := await _entry_error(client):
            return _Probe(entry_error=problem)
        return _Probe(connection=ws, expires=monotonic() + _NEGATIVE_CACHE_TTL_S)
    caps = _parse_caps(response)
    if caps is None:
        return _Probe(
            problem=f"Malformed {INFO_COMMAND} response",
            expires=monotonic() + _TRANSIENT_NEGATIVE_CACHE_TTL_S,
        )
    return _Probe(caps=caps, connection=ws)


def _failed_probe(exc: Exception) -> _Probe:
    """Keep Core's refusal and distinguish it from losing the HA connection."""
    refusal = None
    if isinstance(exc, HomeAssistantCommandError):
        refusal = {"error": str(exc), **exc.refusal_fields()}
    else:
        logger.debug("Home Assistant discovery unavailable", exc_info=exc)
    auth = _auth_rejection_kind(exc)
    if refusal is None and not auth:
        # A transport failure says nothing about installation. Do not cache
        # the exception (or its traceback), or delay recovery after a restart.
        return _Probe(problem=str(exc) or type(exc).__name__, transport_error=exc)
    return _Probe(
        expires=monotonic() + _TRANSIENT_NEGATIVE_CACHE_TTL_S,
        problem=str(exc) or type(exc).__name__,
        refusal=refusal,
        auth=auth,
    )


async def _probe(client: Any, *, strict: bool = False) -> _Probe:
    client = _per_user(client)
    if not getattr(client, "base_url", None) or not getattr(client, "token", None):
        return _Probe()
    cause = None
    async with _get_caps_lock(client):
        probe = _cached(client)
        if probe is None:
            try:
                probe = await _discover(client, strict=strict)
            except Exception as exc:  # noqa: BLE001 - preserve discovery failures
                cause = exc
                probe = _failed_probe(exc)
            if probe.expires is not None or probe.caps or probe.entry_error:
                _PROBES[client] = probe
            elif probe.transport_error is None:
                _PROBES.pop(client, None)
    if (
        strict
        and probe.problem
        and probe.auth != "token"
        and (probe.auth or probe.transport_error or _fallback_allowed())
    ):
        raise ComponentDiscoveryError(probe.problem) from cause
    return probe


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
        "installations without the component.",
        what,
        reason,
    )


def _component_outdated(capability: str) -> None:
    """Only the handshake can establish a capability mismatch."""
    if _fallback_allowed():
        if capability not in _OUTDATED_WARNED:
            _OUTDATED_WARNED.add(capability)
            _warn_of_fallback(capability, "the component does not offer it")
        taking_no_component_path(f"capability {capability}")
        return
    missing = f"The installed ha_mcp_tools component does not offer {capability}."
    embedded = is_embedded_mode()
    raise_tool_error(
        create_error_response(
            ErrorCode.COMPONENT_OUTDATED,
            missing if embedded else f"{missing} Update it {COMPONENT_VIA_MARKETPLACE}",
            suggestions=failed_component_remedies() if embedded else None,
            context={"capability": capability},
        )
    )


def _raise_refusal(what: str, reply: dict[str, Any], context: dict[str, Any]) -> None:
    """Raise an identifiable refusal, leaving malformed replies to the caller."""
    # The pooled client flattens WebSocket refusals. Helper and to-do
    # handlers also return refusals inside a successful command result.
    detail = reply.get("error")
    if isinstance(detail, dict):
        reply = {"error": detail.get("message"), "error_code": detail.get("code")}
    if not isinstance(reply.get("error"), str) or not reply["error"]:
        return
    # SERVICE_CALL_FAILED is the catch-all for native refusals. Its usual
    # suggestion to change service parameters does not apply to a read.
    hints = (
        ["Check Home Assistant logs for details"]
        if ws_failure_code(reply) == ErrorCode.SERVICE_CALL_FAILED
        else None
    )
    raise_core_refusal(what, reply, context, suggestions=hints)


def component_failed(
    what: str,
    reason: str,
    error: BaseException | dict[str, Any] | None = None,
    *,
    context: dict[str, Any] | None = None,
) -> None:
    """Surface the native error, or report an invalid reply as an internal error."""
    if _fallback_allowed():
        _warn_of_fallback(what, reason)
        taking_no_component_path(what)
        return
    context = {"component_path": what, **(context or {})}
    if isinstance(error, HomeAssistantCommandError):
        error = {"error": str(error), **error.refusal_fields()}
    if isinstance(error, dict):
        _raise_refusal(what, error, context)
    if isinstance(error, Exception):
        exception_to_structured_error(error, context=context)
    raise_malformed_reply(what, reason, context=context)


def raise_malformed_reply(
    what: str, reason: str, *, context: dict[str, Any] | None = None
) -> NoReturn:
    """A reply that cannot safely be used or retried on another route."""
    raise_tool_error(
        create_error_response(
            ErrorCode.INTERNAL_ERROR,
            f"{what}: {reason}",
            suggestions=failed_component_remedies(),
            context=context or {"component_path": what},
        )
    )


def _raise_not_an_administrator() -> NoReturn:
    """The component serves administrators only. Never try another route."""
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
    """Return negotiated capabilities or the established no-component route."""
    probe = await _probe(client, strict=strict)
    if probe.entry_error:
        message, suggestion = _ENTRY_ERRORS[probe.entry_error]
        raise_tool_error(
            create_error_response(
                probe.entry_error,
                f"{message} {suggestion}",
                suggestions=[suggestion],
                context={"component_path": INFO_COMMAND},
            )
        )
    if probe.auth == "permission":
        _raise_not_an_administrator()
    if probe.auth == "token":
        # Reconnecting with a token Core just refused would count another
        # failed login. No command following this probe has been sent.
        message = probe.problem or "Home Assistant rejected the access token"
        raise HomeAssistantCommandNotSent(message) from HomeAssistantAuthError(message)
    if probe.transport_error is not None:
        # A failed reconnect leaves the last observation in place. Even
        # legacy fallback must wait for an enabled entry to register.
        previous = _PROBES.get(_per_user(client))
        if previous and previous.entry_error:
            exception_to_structured_error(
                probe.transport_error, context={"component_path": INFO_COMMAND}
            )
        component_failed(
            INFO_COMMAND, str(probe.transport_error), probe.transport_error
        )
        return None
    if probe.problem:
        component_failed(INFO_COMMAND, probe.problem, probe.refusal)
    elif probe.caps is None:
        component_unanswered(INFO_COMMAND, "Home Assistant does not know it")
    elif missing := probe.caps.missing:
        _component_outdated(min(missing))
    return probe.caps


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
        "config_entries_first_enabled",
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
        "effective_area_ids",
        "energy_suggestions",
        "entity_aliases",
        "entity_composed_name",
        "entity_enrich",
        "entity_enrich_full_name",
        "entity_enrich_has_entity_name",
        "entity_entry",
        "entity_lookup",
        "entity_lookup_loaded",
        "entity_restore",
        "exposure_settings",
        "fault_log",
        "flow_outline",
        "flow_step",
        "helper_item",
        "helper_schemas",
        "helper_write",
        "helpers_list",
        "helpers_named",
        "hidden_entities",
        "history_page",
        "integration_commands",
        "integration_commands_all",
        "integration_search",
        "llm_tools",
        "loaded_config",
        "log_time_window",
        "logbook_events",
        "logbook_scoped_pages",
        "name_search",
        "oauth_callbacks",
        "overview",
        "read_file_line_endings",
        "recorder_status",
        "reference_data",
        "reference_data_targets",
        "registries",
        "registry_fields",
        "registry_lookup",
        "scene_ignored_domains",
        "script_lookup",
        "search",
        "search_disabled_entities",
        "search_editor_bodies",
        "search_entity_membership",
        "search_entry_references",
        "search_registry_fields",
        "search_unified",
        "search_visibility",
        "search_visibility_allowlist_authorization",
        "search_visibility_enforce",
        "sensor_option_check",
        "server_entry",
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
    """A partial handshake only reaches here under legacy fallback."""
    if caps is None:
        component_unanswered(f"capability {capability}", "no component answered")
        return False
    if caps.missing:
        return False
    if capability not in caps.capabilities:
        component_failed(INFO_COMMAND, f"Unknown capability {capability}")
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
    _PROBES.pop(_per_user(client), None)


async def component_problem(client: Any, read_error: str | None) -> str | None:
    """Describe discovery or the report's own read without failing ha_report_issue."""
    probe = await _probe(client)
    if probe.auth == "permission":
        return (
            "The ha_mcp_tools component refused this server's token. "
            f"{NON_ADMIN_TOKEN_WARNING}"
        )
    if probe.entry_error:
        return " ".join(_ENTRY_ERRORS[probe.entry_error])
    if probe.problem and probe.transport_error is None and not probe.auth:
        return f"ha_mcp_tools component discovery: {probe.problem}"
    caps = probe.caps
    if caps is None:
        return None
    if caps.missing:
        warning = f"The ha_mcp_tools component {caps.component_version} is outdated for this server."
        if not is_embedded_mode():
            warning += f" Update it {COMPONENT_VIA_MARKETPLACE}"
        return warning
    if read_error:
        return f"Log read through the ha_mcp_tools component: {read_error}"
    return None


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
    except HomeAssistantConnectionError as exc:
        component_failed(name, str(exc), exc)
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


def core_tool_answer(command: str, reply: dict[str, Any]) -> dict[str, Any]:
    """The answer of a Core tool the component ran for ``command``
    (``core_tool.py``), or a tool error carrying what Core refused it with."""
    answer, error = reply.get("answer"), reply.get("error")
    if reply.get("ok") is True and isinstance(answer, dict):
        return answer
    if reply.get("ok") is not False or not isinstance(error, dict):
        raise_malformed_reply(
            f"ha_mcp_tools/{command}", "answered without Core's answer or error"
        )
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_FAILED,
            str(error.get("error_text") or error.get("error")),
            context={"core_error": error},
        )
    )
