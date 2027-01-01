"""Read-only mode — catalog filtering and call-time write blocking (#1569).

When ``Settings.read_only_mode`` is on (Tools-tab toggle in the web UI,
``read_only_mode`` addon option, or ``READ_ONLY_MODE`` env var), or the
HTTP connection uses the ``/readonly`` endpoint:

- ``ReadOnlyToolsTransform`` hides write-capable tools from the MCP
  catalog at list time, except the exempt mixed read/write tools in
  ``READ_ONLY_EXEMPT_TOOLS``.
- ``ReadOnlyMiddleware`` blocks every write operation at call time with
  a structured ``READ_ONLY_MODE`` error — including the write actions
  of the exempt mixed tools, which stay callable for their read
  operations only.

Both consult the live settings singleton per request, so flipping the
toggle in standalone HTTP mode takes effect without a restart (addon
and stdio modes pick it up on restart, like every other feature flag).
The HTTP endpoint additionally restricts its own request context without
changing the shared settings.

A tool counts as write-capable when its ``readOnlyHint`` annotation is
not ``True`` — the same fail-closed default the policy handlers and the
search-proxy categorizer apply to unannotated tools.

The exempt tools are the mixed read/write tools whose read surface has
no pure-read duplicate elsewhere in the catalog — disabling them
outright would make that data unreachable in read-only mode. Each entry
carries an argument-level predicate that decides, per invocation,
whether the call is a read (allowed) or a write (blocked). One call it
cannot judge from its arguments: an LLM API tool of ha_call_assist, which
it lets through and the component refuses unless Home Assistant annotates
the tool as read-only.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.server.middleware.middleware import (
    CallNext,
    Middleware,
    MiddlewareContext,
)
from ha_mcp._vendor.fastmcp.server.transforms import Transform
from ha_mcp._vendor.fastmcp.tools import Tool

from .config import get_global_settings, is_embedded_mode
from .errors import ErrorCode, create_error_response
from .mcp_client_context import refresh_client_tool_list
from .renamed_tools import current_tool_name
from .tool_dispatch import CALL_PROXY_META_TOOLS, coerce_proxy_arguments
from .tools.helpers import raise_tool_error, tool_error_code

if TYPE_CHECKING:
    from ha_mcp._vendor.fastmcp.server.transforms import GetToolNext
    from ha_mcp._vendor.fastmcp.utilities.versions import VersionSpec

logger = logging.getLogger(__name__)

_request_read_only: ContextVar[bool] = ContextVar(
    "ha_mcp_request_read_only", default=False
)


def is_read_only() -> bool:
    """Apply the global setting or the current HTTP endpoint's restriction."""
    return get_global_settings().read_only_mode or _request_read_only.get()


@contextmanager
def read_only_request() -> Iterator[None]:
    """Restrict this request and its nested tool calls without affecting others."""
    token = _request_read_only.set(True)
    try:
        yield
    finally:
        _request_read_only.reset(token)


async def call_as_read[T](call: Awaitable[T], refuse: Callable[[], NoReturn]) -> T:
    """A mixed tool's call through the read proxy; ``refuse`` answers one that
    turns out to write, which some of them know only in the call."""
    if is_read_only():
        return await call
    try:
        with read_only_request():
            return await call
    except ToolError as refused:
        if tool_error_code(refused) == ErrorCode.READ_ONLY_MODE:
            refuse()
        raise


def read_only_remedy_hint() -> str:
    """User-facing guidance for lifting Read Only Mode.

    Deliberately never names the ``/readonly`` endpoint suffix: #2433 wants
    this restriction to hold even for an untrusted model that could talk a
    user into dropping it. The global setting has no such escape-hatch risk,
    so it stays nameable when it is the (or an) active source.
    """
    if get_global_settings().read_only_mode:
        if is_embedded_mode():
            return (
                "To allow changes, the user must turn off the Read Only Mode "
                "switch on the HA-MCP Server device or in the HA-MCP settings "
                "panel."
            )
        return (
            "To allow changes, the user must turn off Read Only Mode in the "
            "ha-mcp settings UI (Tools tab) or the app (add-on) configuration."
        )
    return "This connection is read-only. If changes are needed, ask the user."


class ReadOnlyExemption(NamedTuple):
    """One mixed read/write tool that stays enabled in read-only mode.

    ``blocked_write`` inspects the call arguments and returns ``None``
    when the invocation is a read, or a short human-readable description
    of the write operation when it must be blocked. ``allowed`` is a
    one-line summary of what remains available, surfaced in the error so
    the LLM can self-correct.
    """

    blocked_write: Callable[[dict[str, Any]], str | None]
    allowed: str


def _backup_write(args: dict[str, Any]) -> str | None:
    scope = args.get("scope")
    action = args.get("action")
    # Read-only-safe: per-edit backup listing/viewing/diffing, and snapshot listing
    # (issue #1586 — pure ``backup/info`` read, no tarball mutation).
    # ``diff`` (added in #1632) only reads the stored snapshot and fetches
    # the live config to compare; it never mutates (issue #1944).
    if scope == "edits" and action in ("list", "view", "diff"):
        return None
    if scope == "snapshot" and action == "list":
        return None
    if scope == "settings" and action == "export":
        return None
    return f"scope={scope!r}, action={action!r}"


# ha_manage_app parameters that, set to anything but None, make the call an
# app (add-on) configuration change, which the read-only middleware blocks.
_ADDON_CONFIG_WRITE_PARAMS = (
    "configuration",
    "options",
    "network",
    "boot",
    "auto_update",
    "watchdog",
)


def _addon_write(args: dict[str, Any]) -> str | None:
    action = args.get("action")
    if action:
        return f"action={action!r}"
    for param in _ADDON_CONFIG_WRITE_PARAMS:
        if args.get(param) is not None:
            return f"app (add-on) configuration change ({param}=...)"
    if args.get("array_patch") is not None:
        return "array_patch modification"
    if args.get("websocket"):
        # A WebSocket session's initial message can command mutations
        # (e.g. an ESPHome firmware/compile or devices/update_config command),
        # so it is not statically classifiable as a read — fail closed.
        return "WebSocket proxy session"
    method = str(args.get("method") or "GET").strip().upper()
    if method not in ("GET", "HEAD", "OPTIONS"):
        return f"HTTP {method} proxy request"
    return None


def _energy_write(args: dict[str, Any]) -> str | None:
    mode = args.get("mode")
    if mode == "get":
        return None
    # A mode='set' dry run previews without saving. Strict ``is True``: the
    # middleware sees RAW pre-validation arguments, so a non-bool truthy value
    # (e.g. the string "false") that schema coercion could turn into False
    # must fail closed here.
    if mode == "set" and args.get("dry_run") is True:
        return None
    return f"mode={mode!r}"


# ha_manage_pipeline commands that only read. Everything else is blocked as a
# write: a run or a processed sentence acts on what it matches,
# assist_pipeline/device/capture records a satellite's audio, cloud/status and
# cloud/webrtc/ice_servers answer with credentials, and cloud/subscription also
# raises or clears a repair issue. Reading a chat log only restarts the minutes
# Core keeps that conversation in memory.
PIPELINE_READS = frozenset(
    {
        "assist_pipeline/pipeline/list",
        "assist_pipeline/pipeline/get",
        "assist_pipeline/pipeline/subscribe",
        "assist_pipeline/language/list",
        "assist_pipeline/pipeline_debug/list",
        "assist_pipeline/pipeline_debug/get",
        "assist_pipeline/device/list",
        "assist_satellite/get_configuration",
        "conversation/agent/list",
        "conversation/agent/homeassistant/debug",
        "conversation/agent/homeassistant/language_scores",
        "conversation/sentences/list",
        "conversation/chat_log/subscribe",
        "conversation/chat_log/subscribe_index",
        "stt/engine/list",
        "tts/engine/list",
        "tts/engine/get",
        "tts/engine/voices",
        "wake_word/info",
        "timer_list/item/list",
        "timer_list/item/subscribe",
        "wyoming/info",
        "cloud/alexa/entities",
        "cloud/alexa/entities/get",
        "cloud/google_assistant/entities",
        "cloud/google_assistant/entities/get",
        "cloud/tts/info",
    }
)


#: What Read Only Mode leaves of ha_manage_pipeline.
PIPELINE_ALLOWED = (
    "listing (no command) and Assist's read commands, such as "
    "'assist_pipeline/pipeline/list'"
)

#: What Read Only Mode leaves of ha_call_assist.
ASSIST_ALLOWED = (
    "listing the tools and the LLM APIs (no tool or data), and with llm_api "
    "describing its tools and calling those Home Assistant annotates as read-only"
)


def _command_write(args: dict[str, Any], reads: frozenset[str]) -> str | None:
    """The write a ``command`` tool call makes; the listing (no command) reads."""
    command = args.get("command")
    if command is None or (isinstance(command, str) and command in reads):
        return None
    return f"command={command!r}"


def _assist_write(args: dict[str, Any]) -> str | None:
    """An LLM API tool (``llm_api``) is judged in the call: the tool sends it
    with Read Only Mode named, and the component refuses one Core does not
    annotate as read-only. Every other tool controls devices."""
    if args.get("llm_api") is not None:
        return None
    if args.get("tool") is None and args.get("data") is None:
        return None
    return f"tool={args.get('tool')!r}"


def _security_policy_write(args: dict[str, Any]) -> str | None:
    # ``action`` has no schema default, so an absent key is a malformed call
    # rather than an implicit read — fail closed.
    action = args.get("action")
    if action == "get":
        return None
    return f"action={action!r}"


def _custom_tool_write(args: dict[str, Any]) -> str | None:
    if args.get("list_saved") and not args.get("code") and not args.get("run_saved"):
        return None
    # Sandbox execution gets api_post / ws_send bridges that can write
    # to HA directly, so running code (new or saved) is never a read.
    return "sandbox code execution"


def _updates_write(args: dict[str, Any]) -> str | None:
    # ``action`` defaults to "list" at the schema layer, so a missing action
    # executes as a read (the middleware sees RAW pre-validation arguments —
    # an absent key here means the tool itself will run the list branch).
    action = args.get("action")
    if action in (None, "list", "get"):
        return None
    return f"action={action!r}"


def _blueprint_write(args: dict[str, Any]) -> str | None:
    # Reads (allowed): listing installed blueprints and reading one's
    # metadata/inputs/body. ``substitute`` joins them because it is a pure
    # render — core builds the standalone config in memory and sends it back,
    # touching neither the blueprint store nor any automation/script; writing
    # the rendered config anywhere still needs ha_config_set_automation /
    # ha_config_set_script, which read-only mode blocks. ``import`` (writes a
    # blueprint file), ``save`` (overwrites one with caller-supplied YAML) and
    # ``delete`` stay blocked, and a missing/unknown action fails closed.
    action = args.get("action")
    if action in ("list", "get", "substitute"):
        return None
    return f"action={action!r}"


def _theme_write(args: dict[str, Any]) -> str | None:
    # Reads (allowed): listing installed themes and inspecting the screenshot
    # engine account's saved per-user theme. The latter has no pure-read
    # duplicate anywhere, and it is exactly what a caller needs in Read Only
    # Mode: captures still make the engine persist a theme and still warn about
    # it, so the value must stay inspectable even when restoring it is blocked.
    # Both writes -- the backend default ('set') and the engine-account restore
    # ('set_engine_theme') -- stay blocked. A missing action fails closed.
    if args.get("action") in ("list", "get_engine_theme"):
        return None
    return f"action={args.get('action')!r}"


def _logs_write(args: dict[str, Any]) -> str | None:
    # Reads (allowed): Core's statistics listing and its validation issues,
    # and describe=True, which sends no operation. Strict ``is True`` for the
    # reason given at dry_run above.
    if args.get("describe") is True or args.get("action") in (
        "recorder/list_statistic_ids",
        "recorder/validate_statistics",
    ):
        return None
    return f"action={args.get('action')!r}"


# ha_manage_radio commands and services that only read. Core marks no command
# read-only, so everything else is blocked as a write, including commands that
# look like reads but are not: zwave_js/network_neighbors (Core turns the radio
# off for it), zwave_js/subscribe_log_updates (starts the driver's log
# forwarding), zha/network/backups/create (stores a new network backup) and
# thread/discover_routers (starts an mDNS scan). thread/get_dataset_tlv and
# zha/network/backups/list are reads, but they return the network key, so they
# stay blocked too; zha/network/settings returns it as well and stays allowed,
# as on master.
RADIO_READS = frozenset(
    {
        "zwave_js/node_status",
        "zwave_js/network_status",
        "zwave_js/node_metadata",
        "zwave_js/node_capabilities",
        "zwave_js/node_alerts",
        "zwave_js/get_config_parameters",
        "zwave_js/get_raw_config_parameter",
        "zwave_js/get_provisioning_entries",
        "zwave_js/get_log_config",
        "zwave_js/data_collection_status",
        "zwave_js/get_node_firmware_update_capabilities",
        "zwave_js/is_any_ota_firmware_update_in_progress",
        "zwave_js/is_node_firmware_update_in_progress",
        "zwave_js/check_for_config_updates",
        "zwave_js/lookup_device",
        "zwave_js/parse_qr_code_string",
        "zwave_js/try_parse_dsk_from_qr_code_string",
        "zwave_js/supports_feature",
        "zwave_js/subscribe_config_parameter_updates",
        "zwave_js/subscribe_controller_statistics",
        "zwave_js/subscribe_firmware_update_status",
        "zwave_js/subscribe_new_devices",
        "zwave_js/subscribe_node_statistics",
        "zwave_js/subscribe_node_status",
        "zwave_js/subscribe_rebuild_routes_progress",
        "zwave_js.ping",
        "zha/device",
        "zha/devices",
        "zha/devices/bindable",
        "zha/devices/groupable",
        "zha/group",
        "zha/groups",
        "zha/configuration",
        "zha/network/settings",
        "zha/devices/clusters",
        "zha/devices/clusters/attributes",
        "zha/devices/clusters/attributes/value",
        "zha/devices/clusters/commands",
        "matter/node_diagnostics",
        "matter/ping_node",
        "matter/network_topology",
        "matter/subscribe_network_topology",
        "thread/list_datasets",
        "otbr/info",
        "lorawan/devices/list",
        "lorawan/devices/subscribe",
    }
)


#: Integration commands that only read, so one that got no answer changed nothing.
WS_READS = RADIO_READS | PIPELINE_READS


# Mixed read/write tools whose read surface has no pure-read duplicate
# (verified per tool: ha_get_app cannot proxy-read addon-internal
# APIs; energy prefs and assist pipelines are reachable only through these
# tools, and so is calling a tool of Core's LLM APIs, which ha_list_services
# only lists; edit-backup listing exists nowhere else; the saved-tools
# cache is only listable here; most of ha_manage_radio's reads (RADIO_READS)
# have no pure-read duplicate elsewhere, while its node and network status
# reads overlap ha_get_device / ha_get_system_health but stay reachable here
# mid-management;
# ha_manage_security_policy's policy read is duplicated only by the
# dev-mode-only ha_dev_manage_mcp_server('get_policy')). Everything
# NOT in this table and not ``readOnlyHint=True`` is hidden and blocked
# outright.
#
# ``MANDATORY_TOOLS`` (settings_ui/__init__.py) intentionally needs no special
# case here: every mandatory tool is either ``readOnlyHint=True`` or
# present in this table (``ha_manage_backup``). The e2e test
# ``test_real_catalog_mandatory_tools_stay_available``
# (tests/src/e2e/policy/test_readonly_mode.py) guards that invariant
# against the real registered catalog at PR time, so the two sets
# cannot drift apart silently.
READ_ONLY_EXEMPT_TOOLS: dict[str, ReadOnlyExemption] = {
    "ha_manage_theme": ReadOnlyExemption(
        _theme_write,
        "listing installed themes (action='list') and reading the screenshot "
        "engine account's saved theme (action='get_engine_theme')",
    ),
    "ha_manage_backup": ReadOnlyExemption(
        _backup_write,
        "listing, viewing, and diffing per-edit backups (scope='edits', "
        "action='list', 'view', or 'diff'), listing snapshots "
        "(scope='snapshot', action='list') and exporting settings "
        "(scope='settings', action='export')",
    ),
    "ha_manage_app": ReadOnlyExemption(
        _addon_write,
        "HTTP GET, HEAD and OPTIONS proxy reads of app (add-on) APIs (slug + path, "
        "method='GET', 'HEAD' or 'OPTIONS')",
    ),
    "ha_manage_energy_prefs": ReadOnlyExemption(
        _energy_write,
        "reading the energy configuration (mode='get') and dry-run "
        "previews (mode='set', dry_run=true)",
    ),
    "ha_manage_pipeline": ReadOnlyExemption(
        partial(_command_write, reads=PIPELINE_READS),
        PIPELINE_ALLOWED,
    ),
    "ha_call_assist": ReadOnlyExemption(_assist_write, ASSIST_ALLOWED),
    "ha_manage_custom_tool": ReadOnlyExemption(
        _custom_tool_write,
        "listing saved tools (list_saved=True)",
    ),
    "ha_manage_radio": ReadOnlyExemption(
        partial(_command_write, reads=RADIO_READS),
        "listing the radio's commands, services and entries (no command) "
        "and its read commands, among them Z-Wave node and network status, metadata, "
        "parameter reads, statistics streams and zwave_js.ping, ZHA device, "
        "group, network settings and cluster reads, Matter node diagnostics, "
        "ping and topology, the Thread datasets and border routers "
        "('otbr/info'), and the LoRaWAN devices",
    ),
    # Update listing/details exist only here — ha_get_updates was merged
    # into this tool (issue #1726), so hiding it would remove the read
    # surface entirely.
    "ha_manage_updates": ReadOnlyExemption(
        _updates_write,
        "listing pending updates (action='list', the default) and reading "
        "update details/release notes (action='get')",
    ),
    # Reading the security-policy document has no pure-read duplicate in
    # standard mode: ha_dev_manage_mcp_server('get_policy') is the only other
    # reader and dev mode is off by default. Editing the policy stays
    # blocked — it is exactly the kind of write read-only mode exists for.
    "ha_manage_security_policy": ReadOnlyExemption(
        _security_policy_write,
        "reading the policy document (action='get')",
    ),
    # The recorder's statistics listing and Core's issues with them exist
    # only here.
    "ha_manage_logs": ReadOnlyExemption(
        _logs_write,
        "listing the recorder's statistics (action='recorder/list_statistic_ids'), "
        "reading Core's issues with them (action='recorder/validate_statistics') "
        "and describing any action (describe=true)",
    ),
    # Blueprint listing and reading exist only here — ha_get_blueprint was
    # merged into this tool (issue #2329), so hiding it would remove the read
    # surface entirely.
    "ha_manage_blueprints": ReadOnlyExemption(
        _blueprint_write,
        "listing and reading blueprints (action='list' or 'get') and "
        "rendering a standalone config (action='substitute')",
    ),
}


def is_read_safe(tool: Tool) -> bool:
    """Return True when the tool's annotations declare it read-only."""
    annotations = getattr(tool, "annotations", None)
    return bool(annotations and annotations.read_only_hint is True)


def read_only_visible(tool: Tool) -> bool:
    """Return True when the tool stays in the catalog in read-only mode."""
    return is_read_safe(tool) or tool.name in READ_ONLY_EXEMPT_TOOLS


def _raise_read_only_error(
    name: str, *, blocked_operation: str | None = None, allowed: str | None = None
) -> NoReturn:
    raise_tool_error(
        read_only_error_response(
            name, blocked_operation=blocked_operation, allowed=allowed
        )
    )


async def _refuse_proxied_write(
    context: MiddlewareContext, name: str, **details: str
) -> NoReturn:
    """Refuse a write sent through a call proxy.

    The mode hides every call proxy but the read one, so a client that still
    calls another has an outdated tool list.
    """
    if context.message.name != "ha_call_read_tool":
        await refresh_client_tool_list(context.fastmcp_context)
    _raise_read_only_error(name, **details)


def read_only_error_response(
    name: str, *, blocked_operation: str | None = None, allowed: str | None = None
) -> dict[str, Any]:
    """The structured ``READ_ONLY_MODE`` error for a blocked call to *name*."""
    context: dict[str, Any] = {"tool_name": name, "read_only_mode": True}
    if blocked_operation is not None:
        context["blocked_operation"] = blocked_operation
    if blocked_operation is not None and allowed is not None:
        message = (
            f"Read Only Mode is enabled on this Home Assistant MCP server. "
            f"This call to '{name}' is a write operation "
            f"({blocked_operation}) and was blocked — no changes were made. "
            f"While Read Only Mode is on, '{name}' only supports: {allowed}."
        )
    else:
        message = (
            f"Read Only Mode is enabled on this Home Assistant MCP server. "
            f"'{name}' is a write-capable tool, so the call was blocked — "
            f"no changes were made."
        )
    return create_error_response(
        ErrorCode.READ_ONLY_MODE,
        message,
        suggestions=[
            "Continue with read-only tools — searching, getting, and "
            + "listing data all remain available.",
            read_only_remedy_hint(),
        ],
        context=context,
    )


def require_write_access(tool_name: str) -> None:
    """Reject direct tool execution while Read Only Mode is enabled."""
    if is_read_only():
        _raise_read_only_error(tool_name)


class ReadOnlyToolsTransform(Transform):
    """Hide write-capable tools from the catalog while read-only mode is on.

    Installed before the search transforms so the BM25 index never
    indexes hidden write tools. Consults the live flag per request —
    no-op (and no per-call cost beyond the flag check) while it is off.
    """

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        if not is_read_only():
            return tools
        return [t for t in tools if read_only_visible(t)]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        if tool is None or not is_read_only():
            return tool
        return tool if read_only_visible(tool) else None


class ReadOnlyMiddleware(Middleware):
    """Block write operations at call time while read-only mode is on.

    The catalog filter already hides plain write tools, but the
    middleware is the actual enforcement: it covers calls routed through
    the search proxies, the write actions of the exempt mixed tools, and
    direct calls to hidden tools. Annotation lookups go through an
    unfiltered catalog provider (injected by server.py) and are cached
    (rebuilt on a cache miss — see _classify).
    """

    def __init__(self, *, list_tools: Callable[[], Awaitable[Sequence[Tool]]]) -> None:
        self._list_tools = list_tools
        self._read_safe_cache: dict[str, bool] | None = None

    async def _classify(self, name: str) -> str:
        """Classify ``name`` as 'read', 'write', or 'unknown'.

        Backed by the unfiltered catalog; the cache rebuilds on a miss so
        late-registered tools classify correctly. 'unknown' means the
        tool is not registered at all — the call passes through so the
        caller gets the normal unknown-tool error (nothing executable,
        no write risk). An EMPTY catalog is abnormal (broken lookup) and
        classifies everything 'write' — fail closed rather than letting
        calls through unclassified. If the catalog lookup itself RAISES
        we cannot classify anything, so we block the call with the
        structured READ_ONLY_MODE error rather than let the exception
        propagate opaquely (or, worse, let a future try/except return
        'unknown' and silently fail open).
        """
        if self._read_safe_cache is None or name not in self._read_safe_cache:
            try:
                tools = await self._list_tools()
            except Exception:
                logger.exception(
                    "read-only mode: tool catalog lookup failed while "
                    "classifying %s — blocking the call conservatively",
                    name,
                )
                raise_tool_error(
                    create_error_response(
                        ErrorCode.READ_ONLY_MODE,
                        f"Read Only Mode is enabled on this Home Assistant MCP "
                        f"server, and the tool catalog lookup needed to classify "
                        f"'{name}' as read or write failed. The call to '{name}' "
                        f"was blocked conservatively — no changes were made.",
                        suggestions=[
                            "Retry the call — the catalog lookup may succeed "
                            + "on the next attempt.",
                            "If this persists, the MCP server may be "
                            + "misconfigured; check the server logs.",
                        ],
                        context={"tool_name": name, "read_only_mode": True},
                    )
                )
            self._read_safe_cache = {t.name: is_read_safe(t) for t in tools}
        if name in self._read_safe_cache:
            return "read" if self._read_safe_cache[name] else "write"
        if not self._read_safe_cache:
            return "write"
        return "unknown"

    @classmethod
    def _unwrap_proxy_call(
        cls,
        args: dict[str, Any],
    ) -> tuple[str, dict[str, Any]] | None:
        """Extract the inner (tool, arguments) from a call-proxy envelope.

        The categorized call proxies validate the inner name against
        their category caches BEFORE dispatching — and in read-only mode
        those caches no longer contain the hidden write tools, so a
        proxied write would surface as a generic "tool not found" error
        instead of the explanatory READ_ONLY_MODE one. Unwrapping here
        lets the middleware decide on the inner call first. Mirrors the
        proxy's own double-wrap unwrapping.

        ``arguments`` is coerced at every level (see coerce_proxy_arguments)
        because the proxy accepts it as a JSON string. Returns None when
        there is no usable envelope — including when ``arguments`` is a
        MALFORMED string (json.loads fails, or the JSON is not an object).
        Passing through on a malformed envelope is safe: the proxy
        rejects such ``arguments`` with its own VALIDATION error BEFORE
        the category check and before any dispatch
        (categorized_search.py ~313-352), so no write can occur.
        """
        name = args.get("name")
        arguments = coerce_proxy_arguments(args.get("arguments"))
        while (
            isinstance(name, str)
            and name in CALL_PROXY_META_TOOLS
            and isinstance(arguments, dict)
            and isinstance(arguments.get("name"), str)
        ):
            name = arguments.get("name")
            arguments = coerce_proxy_arguments(arguments.get("arguments"))
        if not isinstance(name, str):
            return None
        if arguments is None:
            # Malformed inner ``arguments`` (a string that fails
            # json.loads, or a non-object JSON value / non-dict type).
            # Pass through: the proxy raises its own VALIDATION error
            # before any dispatch, so nothing can be written. (An absent
            # ``arguments`` key is NOT malformed — it coerces to ``{}``.)
            return None
        return name, arguments

    async def on_call_tool(
        self, context: MiddlewareContext, call_next: CallNext
    ) -> Any:
        if not is_read_only():
            return await call_next(context)

        # RenamedToolAliasMiddleware runs ahead of this one and normally
        # rewrites a retired name before it gets here. Resolving it again costs
        # a dict lookup and removes the ordering dependency: were this gate ever
        # registered ahead of the alias, it would read a name no exemption is
        # keyed on, which does not fail closed.
        name = current_tool_name(context.message.name)
        args = context.message.arguments or {}

        # Call proxies: decide on the INNER call (see _unwrap_proxy_call).
        # Envelope-less proxy calls pass through because the proxy raises its own
        # validation error for a missing inner name. When the inner call is
        # allowed, proxy dispatch re-enters this middleware with the real tool name
        # anyway (harmless re-check, same verdict). ``ha_search_tools`` is not a
        # dispatch proxy; it reaches generic classification below as an unknown
        # synthetic tool, which passes through to the search transform (or the
        # stale-tool hint path when search is disabled).
        if name in CALL_PROXY_META_TOOLS:
            unwrapped = self._unwrap_proxy_call(args)
            if unwrapped is None:
                return await call_next(context)
            inner_name, inner_args = unwrapped
            # The envelope carries whatever name the client knows the tool by.
            # An exemption is keyed on the current one, and a miss here does
            # not block: _classify would call the stale name unknown, which is
            # not "write", and the call would pass straight through to the
            # proxy — which resolves the rename and dispatches the write tool.
            inner_name = current_tool_name(inner_name)
            exemption = READ_ONLY_EXEMPT_TOOLS.get(inner_name)
            if exemption is not None:
                blocked = exemption.blocked_write(inner_args)
                if blocked is None:
                    return await call_next(context)
                logger.info(
                    "read-only mode blocked proxied write operation of %s (%s)",
                    inner_name,
                    blocked,
                )
                await _refuse_proxied_write(
                    context,
                    inner_name,
                    blocked_operation=blocked,
                    allowed=exemption.allowed,
                )
            if await self._classify(inner_name) != "write":
                # 'read' is allowed; 'unknown' falls through to the
                # proxy's own not-found error.
                return await call_next(context)
            logger.info(
                "read-only mode blocked proxied call to write tool %s", inner_name
            )
            await _refuse_proxied_write(context, inner_name)

        exemption = READ_ONLY_EXEMPT_TOOLS.get(name)
        if exemption is not None:
            blocked = exemption.blocked_write(args)
            if blocked is None:
                return await call_next(context)
            logger.info(
                "read-only mode blocked write operation of %s (%s)", name, blocked
            )
            _raise_read_only_error(
                name, blocked_operation=blocked, allowed=exemption.allowed
            )

        if await self._classify(name) != "write":
            # 'read' is allowed; 'unknown' falls through to FastMCP's
            # normal unknown-tool error.
            return await call_next(context)

        logger.info("read-only mode blocked call to write tool %s", name)
        # The mode hides this tool, so the client's list predates the mode.
        await refresh_client_tool_list(context.fastmcp_context)
        _raise_read_only_error(name)
        return None  # py/mixed-returns: unreachable, _raise_read_only_error raises
