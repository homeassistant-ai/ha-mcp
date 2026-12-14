"""
Developer-mode tool for managing the ha-mcp server itself.

It is hidden behind the ``enable_dev_mode`` setting (the
"Developer" section at the bottom of the web settings UI's Server
Settings tab, or the ``HAMCP_ENABLE_DEV_MODE`` env var). When the flag
is off — the default — ``register_dev_tools`` registers nothing, so the
tool does not exist for MCP clients at all.

The settings actions return what the settings page's own handlers return
and save through them, so both show and refuse the same values. What this
module adds are the limits on an agent.

Feature Flag: Set HAMCP_ENABLE_DEV_MODE=true to enable this tool.
"""

import asyncio
import contextlib
import json
import logging
import sys
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from .._version import is_embedded, is_running_in_addon
from ..config import get_global_settings, reset_global_settings
from ..errors import ErrorCode, create_error_response
from ..policy.editing import PolicyCaller, get_policy, set_policy
from ..policy.handlers import pending_rows
from ..renamed_tools import current_tool_name
from ..settings_ui._handlers_advanced import (
    advanced_settings_payload,
    apply_advanced_settings,
)
from ..settings_ui._handlers_server import (
    apply_feature_flags,
    feature_flags_payload,
    write_settings_overrides,
)
from ..settings_ui._handlers_tools import tools_payload
from ..settings_ui._tools_meta import (
    BPS_MANDATORY_TOOLS,
    _get_tool_metadata,
    effective_mandatory_tools,
)
from .coercion import JSON_STRING_COERCION
from .component_api import component_problem, get_component_caps
from .component_server_entry import component_server_entry
from .dev_backup import apply_dev_backup_config, dev_backup_config_fields
from .dev_parameters import SET_TOOL_CHANGES, refuse_unusable_input
from .dev_settings_files import (
    export_settings_file,
    import_settings_file,
    settings_page_answer,
)
from .helpers import (
    exception_to_structured_error,
    extract_tool_error_message,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
)
from .server_version import running_version_report
from .tool_hints import write_hints

logger = logging.getLogger(__name__)

# Feature flag - disabled by default; the toggle lives in the Developer
# section of the web settings UI (Server Settings tab, bottom).
FEATURE_FLAG = "HAMCP_ENABLE_DEV_MODE"

# Delay before a self-affecting action (embedded entry reload) fires, so this
# tool's JSON response flushes to the MCP client before the serving thread is
# torn down. Mirrors
# settings_ui._supervisor._SUPERVISOR_SELF_RESTART_FLUSH_DELAY_S, with more headroom
# because the embedded response may traverse the HA ingress/webhook hop.
SELF_ACTION_FLUSH_DELAY_S = 1.0

# Strong references to in-flight fire-and-forget tasks so the event
# loop's weakref-only task table can't garbage-collect them mid-run.
# Same pattern as settings_ui._supervisor._BACKGROUND_RESTART_TASKS.
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()

_Handler = Callable[..., Awaitable[dict[str, Any]]]

# How the shared policy-editing helpers spell this tool's own actions when
# they build user-facing messages.
_POLICY_CALLER = PolicyCaller("ha_dev_manage_mcp_server", "get_policy", "set_policy")


def is_dev_mode_enabled() -> bool:
    """Check if developer mode is enabled.

    Reads through :func:`config.get_global_settings` so the same
    env-var / override-file / default precedence path applies as
    every other runtime-editable Settings field. ``getattr`` with a
    False default, not attribute access: a settings object without
    this field must mean "dev mode off", never AttributeError.
    """
    return bool(getattr(get_global_settings(), "enable_dev_mode", False))


def _security_policy_access_enabled() -> bool:
    """Check whether dev tools may change tool-security policy state.

    Deliberately NOT read through the ``get_global_settings()`` singleton:
    in stdio deployments the web settings UI runs in a detached sidecar
    process, so its POST resets only the sidecar's own cached settings —
    this process would keep serving the stale value until restart. Reading
    the env var, then the override file, fresh per call keeps the toggle
    live in every deployment mode, in the same env-over-file ORDER the
    settings loader applies. Coercion is per source: an env string is
    parsed with pydantic's truthy set (matching what ``Settings`` would
    have read from the same var), and a file value goes through the
    loader's own ``_coerce_advanced_override_value`` — so the guard can
    never disagree with what Settings and the web UI checkbox read from
    the same file (a hand-edited ``"true"`` string, which the loader
    rejects and renders as OFF, must fail closed here too). The read is a
    tiny synchronous stat/parse, taken inline.
    """
    import os

    from ..config import (
        _coerce_advanced_override_value,
        _read_feature_flag_override_file,
    )

    env_raw = os.environ.get("HAMCP_DEV_SECURITY_POLICY_ACCESS")
    if env_raw is not None:
        return env_raw.strip().lower() in ("1", "true", "t", "yes", "y", "on")
    # The override file is keyed by FIELD name (see
    # _apply_one_advanced_override), not env-var name.
    raw = _read_feature_flag_override_file().get("dev_tools_security_policy_access")
    if raw is None:
        return False
    ok, coerced = _coerce_advanced_override_value(
        "dev_tools_security_policy_access", bool, raw
    )
    return bool(coerced) if ok else False


def _apply_policy_guard_row_locks(fname: str, row: dict[str, Any]) -> None:
    """Reflect the policy-access write guards in a ``list`` row.

    Without this, agents reading the list to choose writable settings
    see ``editable: true`` on rows whose set/reset the guards refuse:
    ``enable_tool_security_policies`` while access is off, and
    ``dev_tools_security_policy_access`` plus
    ``enable_security_policy_tool`` and ``custom_instructions`` always
    (web UI / env var only).
    A row that is ALREADY non-editable (env-pinned) keeps its plain env
    story: the pin refuses the write before these guards would, and
    stamping a policy reason there would misdirect the fix toward the
    wrong lock. The toggle's displayed value is also re-read fresh so a
    sidecar-process edit shows here without a restart, matching what the
    guard enforces.
    """
    if fname == "enable_tool_security_policies":
        if row["editable"] and not _security_policy_access_enabled():
            row["editable"] = False
            row["locked_reason"] = "policy_access_required"
    elif fname == "dev_tools_security_policy_access":
        if row["editable"]:
            row["editable"] = False
            row["locked_reason"] = "web_ui_or_env_only"
        row["value"] = _security_policy_access_enabled()
    elif fname in _HUMAN_ONLY_SETTINGS:
        if row["editable"]:
            row["editable"] = False
            row["locked_reason"] = "web_ui_or_env_only"


def _require_security_policy_access(operation: str) -> None:
    """Refuse ``operation`` unless security-policy access is enabled (#2141).

    Guards every dev-tools surface that can weaken the tool-security
    policies gating the agent itself, so dev mode can stay on for
    everything else while policy override stays off.
    """
    if _security_policy_access_enabled():
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS,
            f"Dev tools may not {operation}: security-policy access is "
            "disabled (dev_tools_security_policy_access=false).",
            context={
                "operation": operation,
                "setting": "dev_tools_security_policy_access",
            },
            suggestions=[
                "Enable 'Dev tools security policy access' in the web "
                "settings UI (Server Settings tab, Developer section), or set "
                "HAMCP_DEV_SECURITY_POLICY_ACCESS=true — it takes effect "
                "without a restart.",
            ],
        )
    )


# Settings dev tools may never write, in either direction, with the refusal
# message and where a human changes them instead.
_HUMAN_ONLY_SETTINGS: dict[str, tuple[str, str]] = {
    "enable_security_policy_tool": (
        "it registers ha_manage_security_policy, which can rewrite the tool "
        "security policies gating the agent.",
        "Change it in the web settings UI (Tool Security Policies tab) or via "
        "the ENABLE_SECURITY_POLICY_TOOL env var.",
    ),
    "dev_tools_security_policy_access": (
        "it is the toggle governing their own access to tool security policies.",
        "Change it in the web settings UI (Server Settings tab, Developer "
        "section) or via the HAMCP_DEV_SECURITY_POLICY_ACCESS env var.",
    ),
    "custom_instructions": (
        "its text is sent to every connected agent as server instructions.",
        "Change it in the web settings UI (Server Settings tab, Advanced) or "
        "via the HAMCP_CUSTOM_INSTRUCTIONS env var.",
    ),
}


def _guard_security_policy_setting(setting: str) -> None:
    """Gate set/reset of the settings that define the dev tools' leash.

    ``_HUMAN_ONLY_SETTINGS`` are refused even with access ON: the agent may
    neither grant nor revoke its own policy access, nor register
    ha_manage_security_policy (#2148; the same end state as unbuckling the
    leash, one restart later), nor rewrite the text steering every agent.
    ``enable_tool_security_policies`` is the gating engine's master switch,
    so writing it needs access.
    """
    if setting in _HUMAN_ONLY_SETTINGS:
        reason, where = _HUMAN_ONLY_SETTINGS[setting]
        raise_tool_error(
            create_error_response(
                ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS,
                f"'{setting}' cannot be changed by dev tools: {reason}",
                context={"setting": setting},
                suggestions=[where],
            )
        )
    if setting == "enable_tool_security_policies":
        _require_security_policy_access(
            "enable or disable the tool-security-policy engine"
        )


def _spawn_background(coro: Any) -> None:
    """Run ``coro`` as a strongly-referenced fire-and-forget task."""
    task = asyncio.get_running_loop().create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


def schedule_deferred_entry_reload(client: Any, entry_id: str) -> None:
    """Reload a config entry after the response-flush delay, fire-and-forget.

    Self-restart path for the embedded server: the reload tears down the
    very worker answering the current request, so it must not run until the
    response has flushed. Failures can only be logged — there is no caller
    left to answer.

    Uses the ``homeassistant.reload_config_entry`` service, whose handler
    shields the call: HA runs aiohttp with ``handler_cancellation=True``, and
    the reload kills the client sending this request. On older Cores the
    config entry's own reload route cancelled itself mid-unload instead and
    stranded the entry in ``UNLOAD_IN_PROGRESS`` until HA restarted.
    """

    async def _reload() -> None:
        await asyncio.sleep(SELF_ACTION_FLUSH_DELAY_S)
        try:
            await client.call_service(
                "homeassistant", "reload_config_entry", {"entry_id": entry_id}
            )
            logger.info("Deferred reload of entry %s requested", entry_id)
        except Exception as exc:
            # A lost reply means the request reached HA and the shielded reload
            # then killed this client — the expected end of a self-restart, not
            # a failure. A connect error or timeout may never have dispatched,
            # so those stay loud. WARNING, not INFO: HA surfaces this package
            # at WARNING and above, so INFO here would log nothing at all.
            if isinstance(exc.__cause__, httpx.ReadError | httpx.RemoteProtocolError):
                logger.warning(
                    "Deferred reload of entry %s dispatched; it tore down this "
                    "connection before the reply arrived (expected)",
                    entry_id,
                )
            else:
                logger.exception("Deferred config-entry reload failed")

    _spawn_background(_reload())


class DevTools:
    """The developer-mode tool for server introspection and settings."""

    def __init__(self, client: Any, server: Any | None = None) -> None:
        self._client = client
        # ``None`` only as a fallback: the registry always passes the server.
        self._server = server

    @tool(
        name="ha_dev_manage_mcp_server",
        tags={"Developer"},
        annotations=write_hints(
            "Manage MCP Server (dev)",
            destructive=True,
            idempotent=False,
            open_world=True,
        ),
    )
    @log_tool_usage
    async def ha_dev_manage_mcp_server(
        self,
        action: Annotated[
            Literal[
                "info",
                "restart",
                "list_pending",
                "approve",
                "deny",
                "list",
                "set",
                "reset",
                "list_tools",
                "set_tool",
                "get_policy",
                "set_policy",
                "get_backup_config",
                "set_backup_config",
                "export_settings",
                "import_settings",
            ],
            Field(
                description=(
                    "info: deployment/version report; restart: restart this "
                    "server. Tool calls blocked on a security-policy approval: "
                    "list_pending / approve / deny. "
                    "Server settings: list / set / reset. Tools tab: "
                    "list_tools / set_tool (enable-disable-pin, LLM-API, security "
                    "gate). Security policies: get_policy / set_policy. Auto-backup "
                    "config: get_backup_config / set_backup_config. The settings "
                    "page's whole-file transfer: export_settings / import_settings."
                )
            ),
        ],
        token: Annotated[
            str | None,
            Field(
                default=None,
                description="Approval token (required for approve/deny)",
            ),
        ] = None,
        setting: Annotated[
            str | None,
            Field(default=None, description="Setting name (required for set/reset)"),
        ] = None,
        value: Annotated[
            bool | int | float | str | None,
            Field(default=None, description="New value (required for set)"),
        ] = None,
        tool: Annotated[
            str | None,
            Field(default=None, description="Tool name (required for set_tool)"),
        ] = None,
        state: Annotated[
            Literal["enabled", "disabled", "pinned"] | None,
            Field(
                default=None,
                description="set_tool: enable, disable, or pin the tool",
            ),
        ] = None,
        llm_api: Annotated[
            bool | None,
            Field(
                default=None,
                description=(
                    "set_tool: expose the tool to HA conversation agents "
                    "(effective only on the embedded custom-component server)"
                ),
            ),
        ] = None,
        gated: Annotated[
            bool | None,
            Field(
                default=None,
                description=(
                    "set_tool: toggle the tool's unconditional security-policy "
                    "rule. In a require-approval list gated=true adds it (every "
                    "call needs approval); in an allow list that rule approves "
                    "the tool, so gated=true removes it. Conditional rules are "
                    "left in place and still apply. gated=true is refused while "
                    "an allow list's unconditional '*' rule approves every tool"
                ),
            ),
        ] = None,
        policy: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "set_policy: the full policy object "
                    "{rule_effect, wait_seconds, approval_ttl_minutes, "
                    "event_decisions_enabled, rules, version, "
                    "schema_version}. Replaces the WHOLE document: a field "
                    "you omit reverts to its default, so send back an "
                    "edited copy of get_policy rather than a fragment "
                    "(omitting event_decisions_enabled switches the "
                    "event-bus approval channel off; omitting rule_effect "
                    "while the stored policy is an allow list is refused)"
                ),
            ),
        ] = None,
        expected_version: Annotated[
            int | None,
            Field(
                default=None,
                description=(
                    "set_policy: the version from your last get_policy, for "
                    "optimistic-concurrency safety (else the policy's own "
                    "version field is used)"
                ),
            ),
        ] = None,
        backup: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "set_backup_config: {field: value} of auto-backup settings "
                    "to change (see get_backup_config for field names)"
                ),
            ),
        ] = None,
        settings_file: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "import_settings: the settings_file from another server's "
                    "export_settings, or a settings page's downloaded JSON"
                ),
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Manage the running ha-mcp server and its settings (developer mode).

        When to use: to read this server's deployment and version report,
        restart it, decide tool calls waiting on a security-policy approval,
        or change what its web settings page changes: the server settings,
        the Tools tab, the tool security policies and the auto-backup
        config. Snapshot Actions and Backup Read Only are human-only controls.

        When NOT to use: to restart Home Assistant use ha_restart; to
        update Home Assistant Apps (add-ons) or Marketplace repositories use
        ha_manage_app / ha_manage_hacs; for HA entity/automation
        configuration use the ha_config_* tools.

        list and list_tools return the settings page's own data. In
        list_tools, a tool missing from states is enabled, and one with
        disabled_by exists only once that setting is on.

        export_settings / import_settings move tool states, security
        policies, entity visibility, feature, server and backup settings, and
        the File & YAML Tools permissions between HA-MCP installations; the
        HA-MCP Server entry's connection moves only through its sidebar panel.

        Restart interrupts this MCP connection in embedded and app
        deployments (the reply arrives just before the server goes down) and
        supports those two deployments only (standalone processes must be
        restarted externally). Enable/disable/pin and most server settings
        take effect only after a restart; LLM-API exposure, security gates,
        and policy edits apply live. Env-pinned settings/tools are read-only
        until the env var is unset.

        These actions can flip security-sensitive state — treat with the
        same care as editing the web UI. The policy-override surfaces
        (approve/deny, set_policy, set_tool with gated=, and set/reset of
        enable_tool_security_policies) additionally require the
        'dev_tools_security_policy_access' setting, which is off by
        default; reads are always available. That setting itself is never
        writable by this tool — change it in the web settings UI or via
        HAMCP_DEV_SECURITY_POLICY_ACCESS.

        EXAMPLES:
        ha_dev_manage_mcp_server("approve", token="abc123")
        ha_dev_manage_mcp_server("set", setting="log_level", value="DEBUG")
        ha_dev_manage_mcp_server("set_tool", tool="ha_write_file", state="disabled")
        ha_dev_manage_mcp_server("set_tool", tool="ha_call_service", gated=True)
        ha_dev_manage_mcp_server("set_backup_config", backup={"enable_auto_backup": False})
        ha_dev_manage_mcp_server("export_settings")  # then, on the other server:
        ha_dev_manage_mcp_server("import_settings", settings_file=<its settings_file>)
        """
        given = {
            "token": token,
            "setting": setting,
            "value": value,
            "tool": tool,
            "state": state,
            "llm_api": llm_api,
            "gated": gated,
            "policy": policy,
            "expected_version": expected_version,
            "backup": backup,
            "settings_file": settings_file,
        }
        server = self._server
        # Each action's handler, the parameters it requires and the optional ones.
        actions: dict[str, tuple[_Handler, tuple[str, ...], tuple[str, ...]]] = {
            "info": (self._server_info, (), ()),
            "restart": (self._restart_server, (), ()),
            "list_pending": (self._list_pending, (), ()),
            "approve": (partial(self._decide_approval, approve=True), ("token",), ()),
            "deny": (partial(self._decide_approval, approve=False), ("token",), ()),
            "list": (self._list_settings, (), ()),
            "set": (self._set_setting, ("setting", "value"), ()),
            "reset": (self._reset_setting, ("setting",), ()),
            "list_tools": (self._list_tool_states, (), ()),
            "set_tool": (self._apply_set_tool, ("tool",), SET_TOOL_CHANGES),
            "get_policy": (partial(get_policy, server), (), ()),
            "set_policy": (self._apply_set_policy, ("policy",), ("expected_version",)),
            "get_backup_config": (self._get_backup_config, (), ()),
            "set_backup_config": (
                partial(apply_dev_backup_config, server),
                ("backup",),
                (),
            ),
            "export_settings": (partial(export_settings_file, server), (), ()),
            "import_settings": (
                partial(import_settings_file, server),
                ("settings_file",),
                (),
            ),
        }
        handler, required, optional = actions[action]
        try:
            refuse_unusable_input(action, given, required, optional)
            return await handler(**{n: given[n] for n in (*required, *optional)})
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            exception_to_structured_error(
                e,
                context={"action": action, "setting": setting, "tool": tool},
                suggestions=["Check server and Home Assistant logs for details"],
            )
            return None  # unreachable; explicit for CodeQL

    # ----- Server settings -----

    async def _list_settings(self) -> dict[str, Any]:
        """The settings page's feature flags and advanced settings."""
        features = await feature_flags_payload(self._server)
        advanced = await advanced_settings_payload(self._server)
        for name, row in features["flags"].items():
            _apply_policy_guard_row_locks(name, row)
        for row in advanced["fields"]:
            _apply_policy_guard_row_locks(row["field"], row)
        return {"success": True, "data": {"features": features, "advanced": advanced}}

    async def _writable_setting(self, setting: str) -> tuple[dict[str, Any], bool]:
        """``setting``'s row, and whether it is a feature flag.

        Raises when dev tools may not write it or no such setting exists.
        """
        _guard_security_policy_setting(setting)
        data = (await self._list_settings())["data"]
        flags = data["features"]["flags"]
        if setting in flags:
            return flags[setting], True
        for row in data["advanced"]["fields"]:
            if row["field"] == setting:
                return row, False
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"Unknown setting: {setting!r}",
                suggestions=["Call ha_dev_manage_mcp_server('list') for valid names"],
            )
        )

    async def _set_setting(
        self, setting: str, value: bool | int | float | str
    ) -> dict[str, Any]:
        """Save one setting through the settings page's own handler."""
        row, is_feature = await self._writable_setting(setting)
        if isinstance(value, str) and row["type"] != "str":
            # Some MCP clients send every value as a string.
            # Lower case, so Python's "True" reads as a boolean too.
            with contextlib.suppress(ValueError):
                value = json.loads(value.lower())
        apply = apply_feature_flags if is_feature else apply_advanced_settings
        return settings_page_answer(await apply(self._server, {setting: value}))

    async def _reset_setting(self, setting: str) -> dict[str, Any]:
        """Drop a setting's stored value, so its default applies again."""
        row, _ = await self._writable_setting(setting)
        if row["origin"] == "env":
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"{setting!r} is pinned by the {row['env_var']} env var; "
                    "unset the env var instead.",
                )
            )
        if row["origin"] == "addon":
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"{setting!r} is managed by the app (add-on) "
                    "configuration; change it there or via "
                    "action='set'.",
                )
            )
        had_override = row["origin"] == "file"
        if had_override:
            failure = await write_settings_overrides({}, remove=setting)
            if failure is not None:
                return settings_page_answer(failure)
            reset_global_settings()
        return {
            "success": True,
            "data": {
                "setting": setting,
                "removed_override": had_override,
                "restart_required": had_override,
            },
        }

    # ----- Tools tab: enable/disable/pin, LLM-API, security gate -----

    async def _list_tool_states(self) -> dict[str, Any]:
        """The Tools tab's data, plus each tool's security gate."""
        from ..policy.model import bare_rule_gates
        from ..policy.persistence import load_policy
        from ..utils.data_paths import get_data_dir

        page = await tools_payload(self._server)
        result: dict[str, Any] = {
            "success": True,
            "data": {
                **page,
                "mandatory_tools": sorted(
                    effective_mandatory_tools(get_global_settings())
                ),
                "gated": None,
                # enabled: the saved flag. live: whether the gating
                # middleware/queue are actually wired (only at startup). They
                # diverge after toggling the flag until a restart.
                "policies_enabled": get_global_settings().enable_tool_security_policies,
                "policies_live": getattr(self._server, "approval_queue", None)
                is not None,
            },
        }
        try:
            policy = load_policy(get_data_dir())
        except ValueError:
            # An empty policy instead would show every tool as not gated.
            result["warnings"] = [
                "tool_policy.json is invalid, so 'gated' is null. Call "
                "get_policy for the parse error."
            ]
        else:
            result["data"]["gated"] = {
                t["name"]: bare_rule_gates(policy, t["name"]) for t in page["tools"]
            }
        return result

    async def _apply_set_tool(
        self,
        tool: str,
        state: str | None,
        llm_api: bool | None,
        gated: bool | None,
    ) -> dict[str, Any]:
        """Apply a Tools-tab change to one tool (state / LLM-API / gate).

        All requested changes are validated (and the policy file read) BEFORE
        anything is written, so a validation failure on one field cannot leave
        another already persisted. ``tool='*'`` is rejected — it is a policy
        wildcard, not a specific tool; author wildcard rules via set_policy.
        """
        # The alias middleware dispatches a *call* on a retired tool name, so
        # the same name arriving as data has to reach the same tool. Without
        # this the stale-catalog client the alias exists for is told its tool
        # is unknown — and on the fallback path, where a failed metadata read
        # skips the unknown-name guard below, the retired name reaches the
        # writers and set_tool reports a gate it never put in force.
        tool = current_tool_name(tool)
        if tool == "*":
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "tool='*' is a policy wildcard, not a specific tool; its "
                    "rule would gate (or, in an allow list, approve) every "
                    "tool. Use set_policy to author a wildcard rule "
                    "deliberately.",
                )
            )
        # The gate flag writes a security-policy rule (#2141); state /
        # llm_api changes stay available without policy access. Checked
        # before any write so a combined state+gated call is refused whole.
        if gated is not None:
            _require_security_policy_access("change a tool's security gate")
        # Reject unknown tool names BEFORE persisting anything: a typo'd
        # security gate ("ha_call_servce") would otherwise save a rule for a
        # nonexistent tool and report success while the intended tool stays
        # ungated. The metadata list includes feature-gated stubs, so a
        # currently-unavailable tool is still configurable. Best-effort: a
        # failed/empty metadata read skips validation (the guard is a typo
        # net, not a security boundary — never brick set_tool over it).

        try:
            known = (
                {t["name"] for t in await _get_tool_metadata(self._server)}
                if self._server is not None
                else set()
            )
        except Exception:
            logger.debug(
                "set_tool name validation skipped: metadata unavailable",
                exc_info=True,
            )
            known = set()
        if known and tool not in known:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"Unknown tool: {tool!r}",
                    suggestions=[
                        "Call ha_dev_manage_mcp_server('list_tools') for valid names"
                    ],
                )
            )
        # Serialize the tool_config + policy read-modify-write against the web
        # save handlers and other set_tool calls via the shared asyncio lock
        # (held on the loop while the file I/O runs in the worker thread);
        # the worker additionally takes the cross-process file lock so the
        # stdio sidecar's handlers can't interleave from another process.
        from ..utils.config_write_lock import get_config_write_lock, run_with_file_lock

        async with get_config_write_lock():
            return await asyncio.to_thread(
                run_with_file_lock, self._write_tool_all, tool, state, llm_api, gated
            )

    def _write_tool_all(
        self, tool: str, state: str | None, llm_api: bool | None, gated: bool | None
    ) -> dict[str, Any]:
        """Preflight-validate every requested change, then write them.

        Validation and the fallible policy read happen before any write, so a
        rejected field (env-pin, mandatory/BPS lock, corrupt policy) cannot
        leave another field already persisted (Codex #1993). Cross-file
        atomicity across tool_config.json and tool_policy.json is still
        best-effort on a raw disk-write failure.
        """
        from ..llm_exposure import LLM_API_CONFIG_KEY
        from ..settings_ui._persistence import (
            env_pinned_tools,
            load_tool_config,
            save_tool_config,
        )

        persist_state = state is not None and self._validate_state_change(
            tool, state, get_global_settings(), env_pinned_tools()
        )
        gate = None if gated is None else self._preflight_gate(tool, gated)

        config = load_tool_config()
        data: dict[str, Any] = {"tool": tool}
        warnings: list[str] = []
        if state is not None:
            data["state"] = state
        if persist_state:
            config["tools"] = {**config.get("tools", {}), tool: state}
        if llm_api is not None:
            config[LLM_API_CONFIG_KEY] = {
                **config.get(LLM_API_CONFIG_KEY, {}),
                tool: llm_api,
            }
            data["llm_api"] = llm_api
            if not is_embedded():
                warnings.append(
                    "LLM-API exposure only affects the embedded custom-component "
                    "server; it has no effect in this deployment."
                )
        if not save_tool_config(config):
            raise_tool_error(
                create_error_response(
                    ErrorCode.INTERNAL_ERROR,
                    "Failed to persist tool config to disk",
                    suggestions=[
                        "Set HA_MCP_CONFIG_DIR to a writable path",
                        "Check the server logs for the underlying OSError",
                    ],
                )
            )
        if gate is not None:
            new_policy, changed = gate
            data["gated"] = gated
            data["policy_rules_changed"] = changed
            warnings.extend(
                self._commit_gate_or_flag_partial(
                    new_policy if changed else None,
                    data,
                    partial=persist_state or llm_api is not None,
                )
            )
        data["restart_required"] = persist_state
        result: dict[str, Any] = {"success": True, "data": data}
        if warnings:
            result["warnings"] = warnings
        return result

    def _preflight_gate(self, tool: str, gated: bool) -> tuple[Any, bool]:
        """The policy with ``tool`` gated or not, and whether its rules changed."""
        from ..policy.model import bare_rule_gates
        from ..policy.persistence import load_policy
        from ..utils.data_paths import get_data_dir

        try:
            policy = load_policy(get_data_dir())
        except ValueError as exc:
            raise_tool_error(
                create_error_response(
                    ErrorCode.CONFIG_INVALID,
                    f"tool_policy.json is invalid: {exc}",
                    suggestions=["Inspect or delete the file, then retry"],
                )
            )
        new_policy, changed = self._apply_gate_to_policy(policy, tool, gated)
        if bare_rule_gates(new_policy, tool) != gated:
            # Only an allow list's bare `*` rule, which approves every
            # tool, leaves the toggle without effect.
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "An unconditional '*' rule in this allow list approves "
                    f"every tool, so {tool} cannot be gated.",
                    suggestions=[
                        "Remove the '*' rule with no conditions first "
                        "(set_policy, or the Tool Security Policies tab), "
                        "then retry.",
                    ],
                )
            )
        return new_policy, changed

    def _commit_gate_or_flag_partial(
        self, new_policy: Any | None, data: dict[str, Any], *, partial: bool
    ) -> list[str]:
        """Commit the gate; on a raw policy-write failure, surface that the
        tool_config (state/LLM-API) change already persisted so the caller
        isn't told the whole operation failed."""
        try:
            return self._commit_gate(new_policy)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            suffix = (
                " The state/LLM-API change WAS already saved — re-run set_tool "
                "with only gated= to finish the gate."
                if partial
                else ""
            )
            raise_tool_error(
                create_error_response(
                    ErrorCode.INTERNAL_ERROR,
                    f"The security-gate policy write failed: {exc}.{suffix}",
                    context={"partial_commit": partial, "persisted": data},
                )
            )
            return []  # unreachable; explicit for CodeQL

    def _commit_gate(self, new_policy: Any | None) -> list[str]:
        """Save the changed policy, if any; returns any warnings."""
        from ..policy.persistence import load_policy, save_policy
        from ..utils.data_paths import get_data_dir

        if new_policy is not None:
            data_dir = get_data_dir()
            # Version re-check before the write. Under the write locks this
            # never fires (preflight and commit share one locked section);
            # it matters when config_file_lock degraded to no-op (exotic FS)
            # — a concurrent cross-process save then surfaces as a loud
            # retryable error instead of being silently clobbered.
            current = load_policy(data_dir)
            if current.version != new_policy.version:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        "policy changed concurrently during set_tool; re-run the call",
                        context={"current_version": current.version},
                    )
                )
            save_policy(data_dir, new_policy)
            self._clear_remember_cache()
        warnings: list[str] = []
        if not get_global_settings().enable_tool_security_policies:
            warnings.append(
                "Tool security policies are disabled "
                "(enable_tool_security_policies=false); this gate is stored but "
                "won't enforce until policies are enabled and the server restarts."
            )
        return warnings

    @staticmethod
    def _validate_state_change(
        tool: str, state: str, settings: Any, env_pinned: dict[str, str]
    ) -> bool:
        """Validate a state change; return whether it should be persisted.

        Rejects env-pinned flips and disabling a mandatory
        tool (base MANDATORY_TOOLS always, plus the BPS-locked set while
        strict best-practices mode is on) — the web Tools tab locks those
        rows, so the headless path must refuse rather than persist a disable
        that apply_tool_visibility silently reverts at startup. Env-pinned
        no-op re-sends return False (nothing to persist); anything else that
        passes returns True.
        """
        if tool in env_pinned:
            if env_pinned[tool] != state:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        f"{tool!r} is pinned by DISABLED_TOOLS / PINNED_TOOLS "
                        f"to {env_pinned[tool]!r}; unset the env var to change it.",
                    )
                )
            return False
        if state == "disabled" and tool in effective_mandatory_tools(settings):
            if tool in BPS_MANDATORY_TOOLS:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        f"Refusing to disable {tool!r} while strict "
                        "best-practices mode (enable_strict_mandatory_bps) is on.",
                        suggestions=[
                            "Turn off strict best-practices mode first, then retry."
                        ],
                    )
                )
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"{tool!r} is a mandatory tool and is always kept enabled; "
                    "it cannot be disabled.",
                )
            )
        return True

    @staticmethod
    def _apply_gate_to_policy(policy: Any, tool: str, gated: bool) -> tuple[Any, bool]:
        """Return (policy, changed) after adding/removing the bare gate rule.

        Pure (no I/O): manages only the bare unconditional rule (when == [])
        for ``tool``; predicate-bearing rules are preserved. Under an allow
        list the bare rule approves the tool, so gating removes it.
        """
        from ..policy.model import Rule

        want_bare = gated != (policy.rule_effect == "allow")
        has_bare = any(r.tool_name == tool and not r.when for r in policy.rules)
        if want_bare and not has_bare:
            # Insert before the first wildcard rule (mirrors the web UI's
            # wildcardInsertIndex): in a require-approval list
            # find_matching_rule() is first-match, so a gate appended after a
            # `*` rule would never supply this tool's remember_minutes /
            # matched_rule. An allow list does not depend on the order.
            rules = list(policy.rules)
            insert_at = next(
                (i for i, r in enumerate(rules) if r.tool_name == "*"), len(rules)
            )
            rules.insert(insert_at, Rule(tool_name=tool))
            updated = policy.model_copy(update={"rules": rules})
            return updated, True
        if not want_bare and has_bare:
            updated = policy.model_copy(
                update={
                    "rules": [r for r in policy.rules if r.tool_name != tool or r.when]
                }
            )
            return updated, True
        return policy, False

    def _clear_remember_cache(self) -> None:
        """Clear the approval remember-cache if a live queue exists."""
        queue = getattr(self._server, "approval_queue", None)
        if queue is not None:
            queue.clear_remember_cache()

    # ----- Tool security policies -----
    #
    # The read/write path itself lives in ``policy.editing`` because
    # ha_manage_security_policy (issue #2148) drives the same document;
    # only the action names in the error messages differ per caller.

    async def _apply_set_policy(
        self, policy: dict[str, Any] | None, expected_version: int | None
    ) -> dict[str, Any]:
        """Write the full tool-security policy (validated, version-guarded)."""
        _require_security_policy_access("rewrite the tool security policy")

        return await set_policy(policy, expected_version, _POLICY_CALLER, self._server)

    # ----- Auto-backup config -----

    async def _get_backup_config(self) -> dict[str, Any]:
        """Return the auto-backup config fields (shared with the web handler)."""
        return {
            "success": True,
            "data": {
                "is_addon": is_running_in_addon(),
                "fields": dev_backup_config_fields(),
            },
        }

    # ----- The running server -----

    async def _server_info(self) -> dict[str, Any]:
        from ..utils.data_paths import get_data_dir

        versions, warnings = await asyncio.to_thread(running_version_report)
        if is_embedded():
            mode = "embedded"
        elif is_running_in_addon():
            mode = "addon"
        else:
            mode = "standalone"
        data: dict[str, Any] = {
            **versions,
            "deployment_mode": mode,
            "python_version": sys.version.split()[0],
            "data_dir": str(get_data_dir()),
        }
        try:
            ha_config = await self._client.get_config()
            data["ha_version"] = ha_config.get("version")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Could not read HA version: {exc}")
        try:
            # strict: an unreachable component is a warning, not "no entry".
            await get_component_caps(self._client, strict=True)
            entry_id = await component_server_entry(self._client)
            if entry_id is None:
                data["component_server_entry"] = None
                if problem := await component_problem(self._client, None):
                    warnings.append(problem)
            else:
                data["component_server_entry"] = {
                    "entry_id": entry_id,
                    "role": (
                        "this server (embedded)"
                        if mode == "embedded"
                        else (
                            "separate in-process server run by the "
                            "ha_mcp_tools component. server_version describes the "
                            f"{mode} server handling this connection, not "
                            "this entry."
                        )
                    ),
                }
        except Exception as exc:  # noqa: BLE001
            # A failing component is a warning, like an unreadable HA version
            # above: the rest of the report stands without it.
            reason = extract_tool_error_message(str(exc))
            warnings.append(f"Could not inspect component server entry: {reason}")
        result: dict[str, Any] = {"success": True, "data": data}
        if warnings:
            result["warnings"] = warnings
        return result

    async def _restart_server(self) -> dict[str, Any]:
        if is_embedded():
            entry_id = await component_server_entry(self._client)
            if entry_id is None:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.COMPONENT_NOT_INSTALLED,
                        "Embedded mode detected but no in-process server "
                        "entry was found to reload.",
                        suggestions=["Reload the ha_mcp_tools integration in HA"],
                    )
                )
            schedule_deferred_entry_reload(self._client, entry_id)
            return {
                "success": True,
                "data": {
                    "scheduled": True,
                    "mode": "embedded",
                    "note": (
                        "Config entry reload scheduled; this connection will "
                        "drop. Reconnect in ~1 minute."
                    ),
                },
            }
        if is_running_in_addon():
            from ..settings_ui._supervisor import _schedule_supervisor_self_restart

            _schedule_supervisor_self_restart(get_global_settings().verify_ssl)
            return {
                "success": True,
                "data": {
                    "scheduled": True,
                    "mode": "addon",
                    "note": (
                        "Supervisor add-on self-restart scheduled; this "
                        "connection will drop. Reconnect in ~1 minute."
                    ),
                },
            }
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "restart is only available in embedded (custom component) "
                "or add-on deployments; restart this standalone process "
                "externally.",
                suggestions=[
                    "Docker: docker restart <container>",
                    "Desktop MCP clients: relaunch the client to respawn "
                    + "the stdio server",
                ],
            )
        )
        return None  # unreachable; explicit for CodeQL

    # ----- Approval queue (runtime) -----

    def _require_queue(self) -> Any:
        """Return the live approval queue or raise a clear error.

        The queue is created at server startup only when
        ``enable_tool_security_policies`` is on. This developer tool always
        runs with a live server, so a missing queue means policies were off at
        startup (or were toggled on without the required restart) — not a
        deployment without a server.
        """
        queue = getattr(self._server, "approval_queue", None)
        if queue is None:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "No active approval queue: tool security policies were not "
                    "enabled when the server started, so the gating middleware "
                    "and its queue are not wired.",
                    suggestions=[
                        "Enable enable_tool_security_policies "
                        "(ha_dev_manage_mcp_server set) and restart the server, "
                        "then retry."
                    ],
                )
            )
        return queue

    async def _list_pending(self) -> dict[str, Any]:
        """List tool calls currently blocked on a security-policy approval."""
        queue = getattr(self._server, "approval_queue", None)
        if queue is None:
            return {
                "success": True,
                "data": {
                    "pending": [],
                    "count": 0,
                    "note": (
                        "No active approval queue — tool security policies were "
                        "not enabled at server startup; nothing is blocked."
                    ),
                },
            }
        pending = pending_rows(queue)
        return {"success": True, "data": {"pending": pending, "count": len(pending)}}

    async def _decide_approval(self, token: str, *, approve: bool) -> dict[str, Any]:
        """Approve or deny one blocked tool call by token."""
        # Deciding an approval is the agent clicking "accept" on its own
        # gated call — the surface #2141 exists to close. list_pending
        # stays open: reading the queue decides nothing.
        _require_security_policy_access("decide a pending approval")
        queue = self._require_queue()
        entry = queue.get(token)
        if entry is None:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "Unknown or expired approval token",
                    suggestions=[
                        "Call ha_dev_manage_mcp_server('list_pending') for live tokens"
                    ],
                )
            )
        decided = queue.approve(token) if approve else queue.deny(token)
        if not decided:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"Token already decided as {entry.decision!r}",
                    context={"current_decision": entry.decision},
                )
            )
        return {
            "success": True,
            "data": {
                "token": token,
                "tool_name": entry.tool_name,
                "decision": "approved" if approve else "denied",
            },
        }


def register_dev_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register the developer-mode tool.

    Registers NOTHING unless developer mode is enabled — the tool is
    invisible to MCP clients by default. Enable via the Developer
    section of the web settings UI or HAMCP_ENABLE_DEV_MODE=true.
    """
    if not is_dev_mode_enabled():
        logger.debug(f"Dev tools disabled (set {FEATURE_FLAG}=true to enable)")
        return

    access = "on" if _security_policy_access_enabled() else "off"
    logger.warning(
        f"Developer mode is ON: ha_dev_manage_mcp_server is registered. It can "
        f"change server settings and tool visibility, and restart the server. "
        f"Rewriting tool security policies and deciding approvals additionally "
        f"require dev_tools_security_policy_access (currently {access})."
    )
    register_tool_methods(mcp, DevTools(client, server=kwargs.get("server")))
