"""Tools whose names moved, and the stored state that has to follow them.

Home Assistant 2026.2 renamed add-ons to apps, and this server's two add-on
tools moved with it. Issue #2329 then folded the two blueprint tools into one
``ha_manage_blueprints``, and #2632 folded ``ha_get_entity_exposure`` into
``ha_get_entity``, the two developer tools into
``ha_dev_manage_mcp_server``, and ``ha_bulk_control`` into
``ha_call_service``. ``RenamedToolAliasMiddleware`` keeps every old name
callable for a client that has not re-listed yet; a folded tool has no
argument adapter, so an old call gets the merged tool's validation reply. A
call on the old exposure name gets ``ha_get_entity``'s reply, where a
registered entity's exposure is in its ``entity_entry.options``.

What does not repair itself is state a user already stored under the old name:
a tool they disabled or pinned in the settings UI, a ``DISABLED_TOOLS`` entry,
a policy rule naming the tool. Those keys are read through the mapping here,
so the setting survives the rename instead of falling back to the default —
which for a disabled write tool means silently re-enabling it.

A consolidation adds two wrinkles a plain rename does not have. Two retired
names can now carry different stored states for one current tool, so the
readers pick the more restrictive one (``rename_retired_keys``'s ``prefer``).
A permission must not grow with the fold either: an allow-list rule of a tool
in ``RETIRED_ACTIONS`` (the blueprint and developer tools) covers only the
actions that tool had, and an LLM API opt-in holds only when every folded name
has it. A rule for ``ha_get_entity_exposure`` moves to ``ha_get_entity`` as it is.
A call on a retired blueprint or developer name carries the old signature,
which ``adapt_retired_arguments`` maps onto the current tool's missing
``action``. Where the current tool drops a name the old one checked,
``renamed_tool_middleware.adapt_retired_call`` has Core check it first. The
other folded tools have no argument adapter: ``ha_bulk_control``'s
``selector`` and ``action`` arguments are refused by ``ha_call_service``'s
own schema.

Policy rules for ``ha_bulk_control`` are not re-keyed: its replacement has a
wider surface, so a rule stays on the retired name and holds every
``ha_call_service`` call until the operator rewrites or removes it.

A parameter can move the same way a tool does. ``RENAMED_PARAMETERS`` keeps
the old parameter name callable for a client that has not re-listed, and
``CLIENT_TOOL_LIST_REFRESH_STEPS`` is what such a client's user has to do.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

# Retired tool name -> the name that serves it today.
RENAMED_TOOLS: dict[str, str] = {
    "ha_get_addon": "ha_get_app",
    "ha_manage_addon": "ha_manage_app",
    # #2329: consolidated, not renamed — both retired tools answer to one
    # action-dispatched tool. A call on either old name needs an ``action``
    # (see ``adapt_retired_arguments``), and stored state for the two can
    # disagree (see ``rename_retired_keys``).
    "ha_get_blueprint": "ha_manage_blueprints",
    "ha_import_blueprint": "ha_manage_blueprints",
    # #2632: folded into ha_get_entity, which lists the exposed entities
    # (``exposed_to``) and answers for entities without a registry entry.
    # State stored for the old tool follows it unless ha_get_entity has its
    # own, so a disabled ha_get_entity_exposure disables ha_get_entity.
    "ha_get_entity_exposure": "ha_get_entity",
    # #2632: folded under a new name, so that state stored for either half
    # stays distinguishable from state set for the merged tool.
    "ha_dev_manage_server": "ha_dev_manage_mcp_server",
    "ha_dev_manage_settings": "ha_dev_manage_mcp_server",
    # #2632: folded into ha_call_service, which takes the same ``operations``
    # rows. Not a plain rename: the retired ``selector``/``action`` mode and its
    # ``dry_run`` are gone, and a call that sends them gets the merged tool's
    # unknown-parameter refusal, not an adapted call. Resolving it here still
    # matters for stored state: a policy rule, a pin or a disabled entry set on
    # the old name must keep applying instead of silently falling back to the
    # default (for a disable, that would re-enable a write tool).
    "ha_bulk_control": "ha_call_service",
}

# Retired names whose policy rules are deliberately not re-keyed. Their
# replacement tool has a wider surface than the retired one (single calls, the
# ws_command escape hatch), so re-keying an allow rule would widen it. A
# require-approval rule stays on the retired name and holds every call of the
# replacement until rewritten.
POLICY_RULES_NOT_REKEYED: frozenset[str] = frozenset({"ha_bulk_control"})

# Retired name -> the actions of the current tool that the retired one offered.
RETIRED_ACTIONS: dict[str, tuple[str, ...]] = {
    "ha_get_blueprint": ("list", "get"),
    "ha_import_blueprint": ("import",),
    "ha_dev_manage_server": ("info", "restart", "list_pending", "approve", "deny"),
    "ha_dev_manage_settings": (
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
    ),
}

# Current tool name -> retired parameter name -> the name that serves it today.
# Only a pure rename belongs here: the value keeps its meaning and its format.
RENAMED_PARAMETERS: dict[str, dict[str, str]] = {
    "ha_config_get_automation": {"identifier": "entity_id"},
    "ha_config_set_automation": {"identifier": "entity_id"},
    "ha_config_remove_automation": {"identifier": "entity_id"},
    "ha_get_automation_traces": {"automation_id": "entity_id"},
}

# How each client re-fetches the tool list, for every text that tells an agent
# its list is stale. Steps are separated by ";" and carry none inside.
CLIENT_TOOL_LIST_REFRESH_STEPS = (
    "Claude Desktop custom connector: disconnect and reconnect it; "
    "server in claude_desktop_config.json: quit and reopen Claude Desktop; "
    "claude.ai: refresh the connector's tools list; Claude Code: /mcp, "
    "reconnect; ChatGPT: open Settings, then the plugin settings, select the "
    "connector and click Refresh tools"
)


def current_tool_name(name: str) -> str:
    """The name a tool answers to today, given any name it has had."""
    from .instance_identifier import canonical_tool_name

    name = canonical_tool_name(name)
    return RENAMED_TOOLS.get(name, name)


def granted_to_every_folded_name(states: Mapping[str, Any], name: str) -> bool:
    """Whether all names folded into ``name``'s current tool are ``True``."""
    current = current_tool_name(name)
    return all(
        states.get(retired) is True
        for retired, target in RENAMED_TOOLS.items()
        if target == current
    )


def rename_retired_keys[T](
    states: Mapping[str, T], *, prefer: Callable[[T, T], T] | None = None
) -> dict[str, T]:
    """Re-key a per-tool mapping onto the current tool names.

    A value already stored under the current name wins: it was set against
    the tool as it is now, while the retired key is inherited.

    When two retired names were folded into one current tool and both carry
    a value, ``prefer(a, b)`` picks the one to keep; readers pass the more
    restrictive choice for their value type (a disabled tool must not come
    back enabled because its sibling was merely pinned). Without ``prefer``
    the later key in iteration order wins, which is only acceptable for
    mappings that cannot disagree.
    """
    renamed: dict[str, T] = {}
    for name, value in states.items():
        if name not in RENAMED_TOOLS:
            continue
        current = current_tool_name(name)
        if current in renamed and prefer is not None:
            renamed[current] = prefer(renamed[current], value)
        else:
            renamed[current] = value
    kept = {name: value for name, value in states.items() if name not in RENAMED_TOOLS}
    return {**renamed, **kept}


def _adapt_get_blueprint(arguments: dict[str, Any]) -> dict[str, Any]:
    # ``ha_get_blueprint`` listed without a path and read one with it.
    return {"action": "get" if arguments.get("path") else "list", **arguments}


def _adapt_import_blueprint(arguments: dict[str, Any]) -> dict[str, Any]:
    return {"action": "import", **arguments}


def _adapt_get_entity_exposure(arguments: dict[str, Any]) -> dict[str, Any]:
    # The assistant filter applied only to the listing, without an entity_id;
    # with one, the old tool only checked the name, and Core still checks it
    # (``renamed_tool_middleware.adapt_retired_call``).
    assistant = arguments.pop("assistant", None)
    if assistant is not None and arguments.get("entity_id") is None:
        arguments["exposed_to"] = assistant
    return arguments


# Retired name -> how its call arguments map onto the current tool's. Only a
# consolidation needs one; a plain rename forwards the arguments unchanged.
_RETIRED_ARGUMENT_ADAPTERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "ha_get_blueprint": _adapt_get_blueprint,
    "ha_import_blueprint": _adapt_import_blueprint,
    "ha_get_entity_exposure": _adapt_get_entity_exposure,
}


def adapt_retired_arguments(
    name: str, arguments: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Rewrite a retired tool's call arguments for the tool that serves it now.

    ``name`` is the name the caller used. Names without an adapter — current
    names and plain renames — return the arguments untouched (``None`` stays
    ``None``). An explicit ``action`` in the arguments is respected.
    """
    adapter = _RETIRED_ARGUMENT_ADAPTERS.get(name)
    if adapter is None:
        return dict(arguments) if arguments is not None else None
    return adapter(dict(arguments or {}))


def retired_parameters_used(
    name: str, arguments: Mapping[str, Any] | None
) -> dict[str, str]:
    """The retired parameter names a call on ``name`` carries, with their current names.

    A retired name sent together with its current name is left out: that
    caller knows the current signature, so the stray argument is rejected like
    any other unknown one instead of replacing the value sent under the
    current name.
    """
    renames = RENAMED_PARAMETERS.get(name)
    if not renames or not arguments:
        return {}
    return {
        old: new
        for old, new in renames.items()
        if old in arguments and new not in arguments
    }


def add_stale_list_warning(result: Any, renames: Sequence[tuple[str, str]]) -> None:
    """Tell the caller of a call served through an old name that its list is stale.

    ``renames`` holds each old name with its current one. The warning joins the
    result's top-level ``warnings`` in both representations: the structured
    content and the JSON text a client without it reads.
    """
    listed = ", ".join(f"`{old}` is now `{new}`" for old, new in renames)
    warning = (
        f"This call used a name from before an ha-mcp update ({listed}). It "
        "was served, but your tool list is a stale copy. Ask the user to "
        f"refresh it ({CLIENT_TOOL_LIST_REFRESH_STEPS}), then start a new "
        "conversation."
    )
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        result.structured_content = {
            **structured,
            "warnings": [*(structured.get("warnings") or []), warning],
        }
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            parsed["warnings"] = [*(parsed.get("warnings") or []), warning]
            block.text = json.dumps(parsed)
