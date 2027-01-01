"""Route component commands to a component of this server's version.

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

from .._version import get_version
from ..client.exceptions import NO_ANSWER_ERRORS
from ..client.rest.transport import NON_ADMIN_TOKEN_WARNING
from ..client.rest_client import (
    HomeAssistantAdminRequiredError,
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
from .core_refusals import raise_core_refusal, refusal_code
from .helpers import (
    exception_to_structured_error,
    raise_tool_error,
    tool_error_from_response,
)
from .no_component import refuse_in_embedded, taking_no_component_path

logger = logging.getLogger(__name__)

# The WS command every component registers; probing it checks existence
# and reads the component's version.
INFO_COMMAND = "ha_mcp_tools/info"

# HA's structured error code for a command no handler is registered for. Routing
# keys off this (via the ``code`` attribute threaded onto
# ``HomeAssistantCommandError``) rather than matching the message text.
UNKNOWN_COMMAND_CODE = "unknown_command"

# A different wire format cannot be read at all.
SUPPORTED_SCHEMA_VERSION = 1


# Revisit an absent installation after 30 seconds, as the file tools do:
# enabling a disabled entry sets the component up without a restart. Never
# cache startup: commands Core registers later answer on connections that are
# already open.
_NEGATIVE_CACHE_TTL_S = 30.0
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
    """The running ``ha_mcp_tools`` component's ``info`` handshake.

    ``component_version`` decides routing: it must equal this server's
    version. ``schema_version`` guards the handshake's wire format.
    ``limits`` are body-size caps. ``timezone`` is the instance's
    ``hass.config.time_zone`` (``None`` when unset), cached for the consumers
    that localize timestamps; nothing routes on it.
    """

    schema_version: int
    component_version: str
    limits: dict[str, Any]
    timezone: str | None = None

    @property
    def outdated(self) -> bool:
        """Whether the component's version differs from this server's: server
        and component release in lockstep, so any difference is unsupported."""
        return self.component_version != SERVER_VERSION


@dataclass(frozen=True)
class _Probe:
    """One discovery result per OAuth user. Never cache exception tracebacks."""

    caps: ComponentCaps | None = None
    connection: Any = None
    expires: float | None = None
    problem: str | None = None
    refusal: HomeAssistantCommandError | None = None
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
    """Malformed data must never be mistaken for an outdated component."""
    if not isinstance(response, dict):
        return None
    result = response.get("result")
    if not isinstance(result, dict):
        return None
    schema = result.get("schema_version")
    if type(schema) is not int or schema < 1:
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
        limits=limits if isinstance(limits, dict) else {},
        timezone=timezone if isinstance(timezone, str) else None,
    )


async def _enabled_states(ws: Any) -> list[Any]:
    """The states of the enabled ``ha_mcp_tools`` config entries.

    A Core without the config-entries API (an unknown command) has none. Any
    other failure of the read raises, since it shows neither."""
    try:
        reply = await ws.send_command("config_entries/get", domain="ha_mcp_tools")
    except HomeAssistantCommandError as exc:
        if not is_unknown_command(exc):
            raise
        return []
    entries = reply["result"]
    return [entry.get("state") for entry in entries if not entry.get("disabled_by")]


async def _entry_error(ws: Any) -> ErrorCode | None:
    """An enabled ``ha_mcp_tools`` config entry rules out absence."""
    states = await _enabled_states(ws)
    if not states:
        return None
    if all(state in ("setup_error", "migration_error") for state in states):
        return ErrorCode.COMPONENT_SETUP_FAILED
    config = (await ws.send_command("get_config"))["result"]
    if config.get("safe_mode") or config.get("recovery_mode"):
        return ErrorCode.COMPONENT_NOT_LOADED
    # Core finished starting without reaching an entry: the integration itself
    # failed (an import or a dependency), and Core does not retry that. Setup
    # can finish between the two reads above, so the entries are read again.
    if (
        config.get("state") == "RUNNING"
        and set(states) == {"not_loaded"}
        and set(await _enabled_states(ws)) == {"not_loaded"}
    ):
        return ErrorCode.COMPONENT_SETUP_FAILED
    return ErrorCode.COMPONENT_STARTING


async def _discover(client: Any, *, strict: bool) -> _Probe:
    """Only an unregistered info command needs an entry lookup."""
    ws = await get_websocket_client(
        url=client.base_url,
        token=client.token,
        verify_ssl=getattr(client, "verify_ssl", None),
    )
    try:
        response = await ws.send_command(INFO_COMMAND)
    except HomeAssistantCommandError as exc:
        if not is_unknown_command(exc):
            raise
        if problem := await _entry_error(ws):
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
        refusal = exc.reworded(str(exc))  # a copy without the traceback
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
# This server's own version, which the component's must equal.
SERVER_VERSION = get_version()


def _warn_of_fallback(what: str, reason: str) -> None:
    """Log that ``legacy_component_fallback`` hid an outdated or failing
    component; the sites that call for the fallback log nothing themselves."""
    logger.warning(
        "legacy_component_fallback is on: %s (%s) takes the route for "
        "installations without the component.",
        what,
        reason,
    )


def _component_outdated(version: str) -> None:
    """Only the handshake can establish a version mismatch."""
    if _fallback_allowed():
        if version not in _OUTDATED_WARNED:
            _OUTDATED_WARNED.add(version)
            _warn_of_fallback(f"component {version}", "it differs from the server's")
        taking_no_component_path(f"component {version}")
        return
    raise_component_outdated(version)


def component_outdated_text(version: str) -> str:
    """The version mismatch and, outside the embedded server, its remedy."""
    differs = (
        f"The installed ha_mcp_tools component is {version or 'unversioned'}, "
        f"and this server is {SERVER_VERSION}; they must be the same version."
    )
    if is_embedded_mode():
        return differs
    return f"{differs} Update it {COMPONENT_VIA_MARKETPLACE}"


def raise_component_outdated(version: str) -> NoReturn:
    """The Outdated error for a component of another version than the server."""
    raise_tool_error(
        create_error_response(
            ErrorCode.COMPONENT_OUTDATED,
            component_outdated_text(version),
            suggestions=failed_component_remedies() if is_embedded_mode() else None,
            context={"component_version": version, "server_version": SERVER_VERSION},
        )
    )


def _refusal_in_result(result: dict[str, Any]) -> HomeAssistantCommandError | None:
    """The refusal a component handler returns inside a successful command's
    result; None when it names none."""
    detail = result.get("error")
    if isinstance(detail, dict):
        message, code = detail.get("message"), detail.get("code")
    else:
        message, code = detail, result.get("error_code")
    if not isinstance(message, str) or not message:
        return None
    return HomeAssistantCommandError(message, code)


def _raise_refusal(
    what: str, refusal: HomeAssistantCommandError, context: dict[str, Any]
) -> NoReturn:
    # SERVICE_CALL_FAILED is the catch-all for native refusals. Its usual
    # suggestion to change service parameters does not apply to a read.
    hints = (
        ["Check Home Assistant logs for details"]
        if refusal_code(refusal) == ErrorCode.SERVICE_CALL_FAILED
        else None
    )
    raise_core_refusal(what, refusal, context, suggestions=hints)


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
    refusal = _refusal_in_result(error) if isinstance(error, dict) else error
    if isinstance(refusal, HomeAssistantCommandError):
        _raise_refusal(what, refusal, context)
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
    refusal = HomeAssistantAdminRequiredError(
        "The ha_mcp_tools component serves administrators only and this "
        "token's user is not an administrator"
    )
    raise tool_error_from_response(
        exception_to_structured_error(
            refusal,
            context={"component_path": INFO_COMMAND},
            suggestions=["Check the Home Assistant token"],
            raise_error=False,
        )
    ) from refusal


async def get_component_caps(
    client: Any, *, strict: bool = False
) -> ComponentCaps | None:
    """The handshake of a component of this server's version, or the
    established no-component route."""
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
    elif probe.caps.outdated:
        _component_outdated(probe.caps.component_version)
    return probe.caps


def component_supports(caps: ComponentCaps | None) -> bool:
    """Whether a component of this server's version answered; an outdated one
    reaches here only under legacy fallback, which takes the no-component
    route."""
    if caps is None:
        component_unanswered(INFO_COMMAND, "no component answered")
        return False
    return not caps.outdated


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
    if caps.outdated:
        return component_outdated_text(caps.component_version)
    if read_error:
        return f"Log read through the ha_mcp_tools component: {read_error}"
    return None


async def component_serves(client: Any) -> bool:
    """Whether a component of this server's version answers."""
    return component_supports(await get_component_caps(client))


async def ask_component(
    client: Any, command: str, **params: Any
) -> dict[str, Any] | None:
    """The component's reply to ``ha_mcp_tools/<command>``. ``None`` when no
    component answers: the caller
    then works from Core's own commands. A command not sent, refused or
    answered without a result is :func:`component_failed`."""
    return await _ask(client, command, params, None)


async def write_through_component(
    client: Any, command: str, context: dict[str, Any], /, **params: Any
) -> dict[str, Any] | None:
    """:func:`ask_component` for a command that writes: one sent without an
    answer may have been applied, so its error has ``context`` and
    ``write_outcome_unknown``."""
    return await _ask(client, command, params, context)


async def _ask(
    client: Any,
    command: str,
    params: dict[str, Any],
    write_context: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not await component_serves(client):
        return None
    name = f"ha_mcp_tools/{command}"
    try:
        result = await client.run_ws_command({"type": name, **params})
    except NO_ANSWER_ERRORS as exc:
        sent = not isinstance(exc, HomeAssistantCommandNotSent)
        if write_context is not None and sent:
            exception_to_structured_error(
                exc, context={**write_context, "write_outcome_unknown": True}
            )
        if not isinstance(exc, HomeAssistantConnectionError):
            raise
        component_failed(name, str(exc), exc)
        return None
    except HomeAssistantCommandError as refusal:
        if is_unknown_command(refusal):
            invalidate_caps(client)
        component_failed(name, f"refused: {refusal}", refusal)
        return None
    if isinstance(result, dict):
        return result
    component_failed(name, "answered without a result")
    return None


async def ask_core_tool(
    client: Any, tool: str, args: dict[str, Any], what: str, suggestions: list[str]
) -> dict[str, Any] | None:
    """The answer of ``tool`` of Core's own LLM API, run in process, or
    ``None`` when no component answers. For a tool that looks one item up: its
    own refusal is raised as not found, as ``{what}: <Core's text>``."""
    from .core_refusals import raise_core_refusal

    reply = await ask_component(
        client,
        "llm_tool_call",
        api="homeassistant",  # Core's llm.LLM_API_HOME_ASSISTANT
        tool=tool,
        args=args,
    )
    code: ErrorCode | None = None
    match reply:
        case None:
            return None
        case {"result": {"data": dict() as data, "error": error}} if not error:
            return data
        # ``error`` is the type of what the tool raised: its own refusal, or a
        # refused argument or a crash, which is no answer about the item.
        case {"raised": {"error": "HomeAssistantError"} as raised}:
            code = ErrorCode.RESOURCE_NOT_FOUND
        case {"raised": dict() as raised} | {"result": {"data": dict() as raised}}:
            pass
        case _:
            component_failed("ha_mcp_tools/llm_tool_call", f"no answer from {tool}")
            return None
    refusal = HomeAssistantCommandError(
        str(raised.get("error_text") or raised.get("error"))
    )
    raise_core_refusal(what, refusal, args, suggestions, code=code)
    return None  # py/mixed-returns: explicit terminal; the call above is NoReturn


def core_tool_refusal(reply: dict[str, Any]) -> dict[str, Any] | None:
    """The error response carrying what Core refused a tool the component ran
    (``core_tool.py``) with; None when Core answered it."""
    if reply["ok"]:
        return None
    error = reply["error"]
    refusal = create_error_response(
        ErrorCode.VALIDATION_FAILED,
        str(error.get("error_text") or error.get("error")),
        context={"core_error": error},
    )
    return refusal


def core_tool_answer(reply: dict[str, Any]) -> dict[str, Any]:
    """The answer of a Core tool the component ran, or a tool error carrying
    what Core refused it with."""
    if (refusal := core_tool_refusal(reply)) is not None:
        raise_tool_error(refusal)
    answer: dict[str, Any] = reply["answer"]
    return answer
