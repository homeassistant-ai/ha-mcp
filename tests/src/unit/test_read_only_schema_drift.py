"""Schema-drift guard for the write predicates of Read Only Mode's exempt tools.

Each mixed read/write tool in ``READ_ONLY_EXEMPT_TOOLS`` decides from argument
names whether a call writes. The manifests here pin those names, and every other
parameter of the tool, against the real tool signatures.
"""

import ast
from pathlib import Path

import pytest

from ha_mcp.read_only import READ_ONLY_EXEMPT_TOOLS

_SRC_TOOLS_DIR = Path(__file__).resolve().parents[3] / "src" / "ha_mcp" / "tools"

# Module that defines each exempt tool's ``@tool`` / ``@mcp.tool`` method.
_EXEMPT_TOOL_MODULES = {
    "ha_manage_backup": "backup.py",
    "ha_manage_app": "tools_addons.py",
    "ha_manage_energy_prefs": "tools_energy.py",
    "ha_manage_pipeline": "tools_assist_pipeline.py",
    "ha_call_assist": "tools_call_assist.py",
    "ha_manage_custom_tool": "tools_code.py",
    "ha_manage_radio": "tools_radio.py",
    "ha_manage_updates": "tools_updates.py",
    "ha_manage_security_policy": "tools_security_policy.py",
    "ha_manage_theme": "tools_themes.py",
    "ha_manage_blueprints": "tools_blueprints.py",
    "ha_manage_logs": "tools_logs_manage.py",
}

# The ha_manage_app parameters that each make a call an app (add-on) config
# change. Pinned here, so one the read-only predicate stops checking fails
# below rather than silently passing.
_ADDON_CONFIG_WRITE_PARAMS_MANIFEST = (
    "configuration",
    "options",
    "network",
    "boot",
    "auto_update",
    "watchdog",
)

# INDEPENDENT, hardcoded manifests of the argument names each exempt
# tool's write predicate inspects. These are duplicated here ON PURPOSE
# (not derived from the predicates): if a future edit drops a name from a
# predicate — silently reclassifying that write as a read — this manifest
# still lists it and the equality / signature assertions below fail until
# the change is consciously acknowledged here. A parameter rename in the
# tool likewise fails this test, telling the maintainer to re-review the
# read-only predicate.
_EXEMPT_INSPECTED_ARGS = {
    "ha_manage_theme": {"action"},
    "ha_manage_logs": {"action", "describe"},
    "ha_manage_backup": {"scope", "action"},
    "ha_manage_app": {
        "action",
        *_ADDON_CONFIG_WRITE_PARAMS_MANIFEST,
        "array_patch",
        "websocket",
        "method",
    },
    "ha_manage_energy_prefs": {"mode", "dry_run"},
    "ha_manage_pipeline": {"command"},
    "ha_call_assist": {"tool", "data", "llm_api"},
    "ha_manage_custom_tool": {"list_saved", "code", "run_saved"},
    "ha_manage_radio": {"command"},
    "ha_manage_updates": {"action"},
    "ha_manage_security_policy": {"action"},
    "ha_manage_blueprints": {"action"},
}

# REVERSE-direction manifests: every signature parameter of an exempt tool
# that the predicate does NOT inspect, each one deliberately classified as
# safe because it is gated by an inspected dispatch field (scope/action/
# mode/method/websocket) or has no mutation capability at all. Together
# with ``_EXEMPT_INSPECTED_ARGS`` these must EXACTLY cover the real tool
# signature — so adding a NEW parameter to an exempt tool fails the
# partition test below until someone consciously classifies it. Without
# this, a new write-capable parameter (one that mutates outside the
# dispatch fields the predicate inspects) would silently classify as a
# read in Read Only Mode.
_EXEMPT_GATED_OR_READ_ARGS = {
    # data: the fields of an action the predicate lets through, never sent with
    # describe; limit, offset and query page and filter the listing client-side.
    "ha_manage_logs": {"data", "limit", "offset", "query"},
    "ha_manage_theme": {
        # Consumed only under the action dispatch the predicate inspects:
        # the backend-default write payload ('set')...
        "theme_name",
        "theme_name_dark",
        # ...and the engine-account restore payload plus its compare guard
        # ('set_engine_theme'). Both actions are blocked outright, so these
        # carry no mutation capability of their own in read-only mode.
        "value",
        "expected_current",
        # Unconditional overwrite on set_engine_theme, itself a blocked action.
        "force",
        "detail_level",  # how much of Core's answer the 'list' read returns
    },
    "ha_manage_backup": {
        # Consumed only under the (scope, action) dispatch the predicate
        # inspects: snapshot create/restore payloads...
        *("name", "backup_id", "restore_database", "restore_addons"),
        *("restore_folders", "restore_homeassistant", "include_homeassistant"),
        *("include_database", "include_addons", "include_all_addons"),
        *("include_folders", "locations", "restore_password"),
        # snapshot delete confirmation flag — the dispatch blocks (snapshot,
        # delete) outright, so confirm has no mutation capability of its own.
        "confirm",
        # ...edits create payload / list filters and folder (list is a read),
        *("domain", "entity_id", "from_previous_dir"),
        # ...edits view selector (read) / delete target (blocked), edits
        # delete filter (blocked), list pagination (read), and the
        # snapshot configure and settings import payloads (both blocked).
        *("backup_name", "older_than_days", "limit", "settings_file"),
        *("update_backup_settings", "backup_settings", "default_backup_mount"),
    },
    "ha_manage_app": {
        # Read-path selectors/modifiers of the allowed GET proxy.
        *("slug", "path", "debug", "port", "offset", "limit", "summarize"),
        *("python_transform", "request_headers", "timeout"),
        # The request body: the method check blocks every method but the safe
        # ones (GET, HEAD, OPTIONS), and the websocket check its use as the
        # initial message.
        *("body", "body_base64"),
        # WebSocket-only modifiers, gated by the inspected websocket flag.
        *("wait_for_close", "message_limit", "message_offset", "subprotocols"),
        "send_messages",
        # Lifecycle, store and registry payloads require a corresponding action.
        *("action_options", "repository", "registry"),
    },
    "ha_manage_energy_prefs": {
        # Get-mode inspection and write payloads gated by mode/dry_run.
        "include_statistics",
        "include_schema",
        "config",
        "config_hash",
        "include_suggestions",
    },
    "ha_manage_pipeline": {
        # ``data`` goes with the inspected ``command``; ``listen`` and
        # ``timeout`` only decide a wait, ``integration`` narrows the listing.
        *("data", "listen", "timeout", "integration"),
        # The strict best-practices middleware takes it out before the tool runs.
        "BestPracticeKey",
    },
    "ha_call_assist": {
        # Both only decide a wait; the middleware takes the key out, as above.
        *("wait", "timeout", "BestPracticeKey"),
    },
    "ha_manage_custom_tool": {
        # (The FastMCP-injected ``ctx`` Context is excluded by
        # _decorated_tool_param_names itself — not a caller argument.)
        # Modifiers of the code-execution path, which is blocked outright.
        "justification",
        "save_as",
    },
    "ha_manage_radio": {
        # The radio and the command's fields are sent only with the
        # inspected ``command``, whose writes are blocked before they run,
        # so none is independently write-capable. ``listen`` only decides
        # how long a sent command's events are collected and ``timeout`` how
        # long its answer is waited for; ``confirm`` only unlocks commands
        # that are all writes.
        *("radio", "data", "listen", "timeout", "confirm"),
    },
    "ha_manage_updates": {
        # Write-action targets and payloads: the inspected ``action`` blocks them...
        *("entity_ids", "groups", "backup", "version", "channel"),
        *("repairs", "flow_id", "config", "menu_choice", "abort"),
        # ...and read-path modifiers of the allowed list/get actions.
        *("include_skipped", "include_release_notes", "language"),
        "release_notes_offset",
    },
    "ha_manage_security_policy": {
        # Both carry the write payload for action='set', which the
        # inspected ``action`` dispatch blocks before either is read.
        "policy",
        "expected_version",
    },
    "ha_manage_blueprints": {
        # Selector for the allowed reads (list/get/substitute) and for the
        # blocked delete — the inspected ``action`` decides which, so it
        # carries no mutation capability of its own.
        "domain",
        "path",
        # Import-only: the source URL. action='import' is blocked outright, so
        # it is not independently write-capable.
        "url",
        # Shared by the two blocked writes (import / save), which the inspected
        # ``action`` refuses before either is read.
        "overwrite",
        # The save payload and the origin URL stamped into its metadata.
        # action='save' is blocked outright, so neither can write on its own.
        "yaml",
        "source_url",
        # Rendering inputs for action='substitute', a pure in-memory render
        # that writes nothing.
        "input",
        # Delete confirmation gate — action='delete' is already blocked, and
        # confirm only decides whether that blocked action would proceed.
        "confirm",
    },
}


def _is_tool_decorated(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Attribute) and target.attr == "tool":
            return True
        if isinstance(target, ast.Name) and target.id == "tool":
            return True
    return False


def _decorated_tool_param_names(module_path: Path, tool_name: str) -> set[str]:
    """Return the parameter names of the ``@tool``-decorated function that
    backs ``tool_name`` (both the ``@tool(name=...)`` class-method pattern
    and the ``@mcp.tool(...)`` closure pattern, where the function name IS
    the tool name)."""
    tree = ast.parse(module_path.read_text(encoding="utf-8"))

    def _names_match(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        # @tool(name="ha_...") explicit name kwarg.
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call):
                for kw in dec.keywords:
                    if (
                        kw.arg == "name"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value == tool_name
                    ):
                        return True
        # @mcp.tool(...) closure: function name is the tool name.
        return node.name == tool_name and _is_tool_decorated(node)

    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and _names_match(
            node
        ):
            args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            return {a.arg for a in args if a.arg not in ("self", "ctx")}
    raise AssertionError(
        f"could not locate the @tool-decorated function for {tool_name} "
        f"in {module_path.name}"
    )


class TestExemptPredicateSchemaDrift:
    """Each exempt tool's write predicate inspects argument names that must
    exist on the real tool. A parameter rename (or a silent predicate edit)
    fails here so the maintainer re-reviews the read-only classification."""

    @pytest.mark.parametrize("tool_name", sorted(_EXEMPT_INSPECTED_ARGS))
    def test_inspected_args_exist_in_tool_signature(self, tool_name):
        module_path = _SRC_TOOLS_DIR / _EXEMPT_TOOL_MODULES[tool_name]
        real_params = _decorated_tool_param_names(module_path, tool_name)
        for arg in sorted(_EXEMPT_INSPECTED_ARGS[tool_name]):
            assert arg in real_params, (
                f"read-only predicate for {tool_name} inspects {arg!r}, but "
                f"that parameter no longer exists on the tool "
                f"({module_path.name}). Re-review the read-only write "
                f"predicate in read_only.py — a rename may have reclassified "
                f"a write as a read."
            )

    @pytest.mark.parametrize("param", _ADDON_CONFIG_WRITE_PARAMS_MANIFEST)
    def test_each_addon_config_write_param_is_blocked(self, param):
        """Each config-change parameter alone makes ha_manage_app a write,
        at any value but None, even False: one the predicate stops checking would let that
        app (add-on) config change slip through as a read."""
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_app"].blocked_write
        assert rule({"slug": "x", param: False}) is not None

    def test_addon_config_write_params_are_real_tool_args(self):
        module_path = _SRC_TOOLS_DIR / _EXEMPT_TOOL_MODULES["ha_manage_app"]
        real_params = _decorated_tool_param_names(module_path, "ha_manage_app")
        for arg in _ADDON_CONFIG_WRITE_PARAMS_MANIFEST:
            assert arg in real_params, (
                f"the config-write manifest lists {arg!r}, absent from "
                f"ha_manage_app's signature ({module_path.name})"
            )

    @pytest.mark.parametrize("tool_name", sorted(_EXEMPT_INSPECTED_ARGS))
    def test_every_tool_param_is_deliberately_classified(self, tool_name):
        """REVERSE drift guard: the inspected + gated-or-read manifests
        must exactly cover the real tool signature, with no overlap.

        The forward test above catches a predicate inspecting a renamed
        parameter; this one catches the more dangerous direction — a NEW
        parameter added to an exempt tool that the predicate never sees.
        Without it, a new write-capable parameter (one that mutates
        outside the dispatch fields the predicate inspects) would
        silently classify as a read in Read Only Mode."""
        module_path = _SRC_TOOLS_DIR / _EXEMPT_TOOL_MODULES[tool_name]
        real_params = _decorated_tool_param_names(module_path, tool_name)
        inspected = _EXEMPT_INSPECTED_ARGS[tool_name]
        gated = _EXEMPT_GATED_OR_READ_ARGS[tool_name]

        overlap = inspected & gated
        assert not overlap, (
            f"{tool_name}: {sorted(overlap)} appear in BOTH the inspected "
            f"and gated-or-read manifests — each parameter must be "
            f"classified exactly once."
        )

        unclassified = real_params - inspected - gated
        assert not unclassified, (
            f"{tool_name} gained parameter(s) {sorted(unclassified)} that "
            f"the read-only review has not classified. Decide whether each "
            f"can trigger a write in Read Only Mode: if yes, add it to the "
            f"predicate in read_only.py AND to _EXEMPT_INSPECTED_ARGS; if "
            f"it is gated by an inspected dispatch field or has no mutation "
            f"capability, add it to _EXEMPT_GATED_OR_READ_ARGS with a "
            f"comment saying why."
        )

        stale = (inspected | gated) - real_params
        assert not stale, (
            f"{tool_name}: manifest entries {sorted(stale)} no longer exist "
            f"on the tool signature ({module_path.name}) — remove them and "
            f"re-confirm the read-only classification still holds."
        )
