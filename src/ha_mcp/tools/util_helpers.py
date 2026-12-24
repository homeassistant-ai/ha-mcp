"""
Shared utility functions for MCP tool modules.

This module provides common helper functions used across multiple tool registration modules.
"""

import logging
import posixpath
import urllib.parse
from collections.abc import Mapping
from typing import Any, NamedTuple, cast

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantConnectionError,
    HomeAssistantError,
)
from ..errors import ErrorCode, create_error_response
from ..redaction import sentinel_option_keys
from .config_entry_flow import COMPONENT_DOMAIN, is_component_domain
from .helpers import core_error_message, raise_tool_error
from .no_component import no_component_only

logger = logging.getLogger(__name__)

# Mapping from service name to the expected resulting primary state. The single
# source of truth (imported by both ``tools_service`` and ``device_control``): it
# is the confirmation HINT the server hands the component's ``call_service`` /
# ``bulk_call_service`` command so the component confirms only on REACHING that
# state (skipping a multi-phase service's intermediate states and attribute-only
# noise) and short-circuits an idempotent no-op. ``.get(service)`` is ``None`` for
# every service without a known primary state (``set_temperature`` /
# ``set_fan_mode`` / …) — a ``None`` hint keeps today's any-first-event
# confirmation. Lives here (a low-level module both consumers already import from)
# so the two write paths share one map with no import cycle. The legacy
# WS-subscribe verifier (``tools_service._verify_state_change``) reads it too.
_SERVICE_TO_STATE: dict[str, str] = {
    "turn_on": "on",
    "turn_off": "off",
    "open": "open",
    "close": "closed",
    "lock": "locked",
    "unlock": "unlocked",
}


def is_single_entity_target(entity_id: str | None) -> bool:
    """True when ``entity_id`` looks like exactly one real, literal entity ID.

    False for two shapes a not-found/unavailable lookup miss cannot settle
    anything about:

    * A comma-separated multi-target list ("light.a,light.b") — a valid
      service-call payload the single-entity ``/api/states/<id>`` endpoint
      has no syntax for, so its 404 on the literal joined string proves
      nothing about the individual targets.
    * A Home Assistant magic broadcast target — ``ENTITY_MATCH_ALL`` ("all")
      or ``ENTITY_MATCH_NONE`` ("none"), both defined in
      ``homeassistant/const.py`` and neither a literal entity in the state
      machine, so a states-endpoint miss for either is expected and proves
      nothing about whether the underlying service call can succeed.

    A normal entity ID always has a ``domain.object_id`` shape (contains a
    dot); the absence of one is the general, defensive signal used here
    rather than hardcoding just "all"/"none" by name, so any other future
    magic target is covered the same way.
    """
    return entity_id is not None and "," not in entity_id and "." in entity_id


def websocket_error_message(error: Any) -> str:
    """Extract a readable message from a Home Assistant websocket error."""
    if isinstance(error, dict):
        return str(error.get("message", error))
    return str(error)


async def search_related(
    client: Any, item_type: str, item_id: str, warnings: list[str]
) -> dict[str, Any] | None:
    """Core's ``search/related`` answer for one item, the Related set its UI shows.

    None, with the reason in ``warnings``, when Core does not answer it.
    """
    try:
        result = await client.send_websocket_message(
            {"type": "search/related", "item_type": item_type, "item_id": item_id}
        )
    except HomeAssistantError as e:
        warnings.append(f"related unavailable: {e}")
        return None
    if not result.get("success"):
        reason = core_error_message(result.get("error") or "request failed")
        warnings.append(f"related unavailable: {reason}")
        return None
    return cast(dict[str, Any], result["result"])


def summarize_theme_listing(raw_themes: dict[str, Any]) -> dict[str, Any]:
    """Summarize a ``frontend/get_themes`` result into names, modes and defaults.

    Returns theme NAMES and the mode names of each theme's ``modes`` block, not
    the full per-theme CSS variable dicts (installed community themes can carry
    hundreds of variables; listings are a discovery/verify surface, not a
    content dump).
    """
    themes_value = raw_themes.get("themes")
    if not isinstance(themes_value, dict):
        themes_value = {}
    theme_names = sorted(themes_value)
    return {
        "themes": theme_names,
        "count": len(theme_names),
        "modes": {
            name: sorted(theme["modes"])
            for name, theme in sorted(themes_value.items())
            if "modes" in theme
        },
        "default_theme": raw_themes.get("default_theme"),
        "default_dark_theme": raw_themes.get("default_dark_theme"),
    }


def unwrap_service_response(result: dict[str, Any]) -> dict[str, Any]:
    """Extract service_response from HA call_service result.

    HA's call_service with return_response wraps results in
    {"changed_states": [...], "service_response": {...}}.
    Returns service_response if present and is a dict, otherwise the original result.

    Deliberately NOT the same rule as ``service_response.split_return_response_envelope``,
    which powers ha_call_service: that one returns the response whatever its type and
    reports the whole reply only when the key is absent. The two disagree solely for a
    NON-DICT ``service_response`` (this helper hands back the envelope, the split hands
    back the value). Consumers here read component services that always answer with a
    dict, so the divergence is unreachable — but do not "align" one to the other
    without checking those ~20 call sites.
    """
    sr = result.get("service_response")
    return sr if isinstance(sr, dict) else result


# WebSocket commands that mutate persistent state in a way that bypasses a
# wrapping MCP tool's validation (auto-backup, config-hash optimistic locking,
# registry invariant checks), each with that tool. Both raw WebSocket surfaces
# enforce it through `raw_ws_refusal()` below, so they stay in lockstep.
# Device `remove_config_entry` stays blocked: Core keeps it as a deprecated
# alias of `remove` until 2027.9.
BLOCKED_WS_WRITE_COMMANDS: dict[str, str] = {
    "lovelace/config/save": "ha_config_set_dashboard",
    # Empties a dashboard with no backup and no hash check; the delete tool would
    # remove the dashboard itself.
    "lovelace/config/delete": "ha_config_set_dashboard",
    "ha_mcp_tools/dashboard_edit": "ha_config_set_dashboard",
    "lovelace/dashboards/create": "ha_config_set_dashboard",
    "lovelace/dashboards/delete": "ha_config_delete_dashboard",
    "lovelace/dashboards/update": "ha_config_set_dashboard",
    # Resource writes carry the same wrapping-tool validation as the
    # dashboard commands above -- auto-backup, the #1072 HA-config-YAML
    # misroute rejection, the inline size cap, and the data:-URL routing
    # guard all live in ha_config_set_dashboard_resource (#2060).
    "lovelace/resources/create": "ha_config_set_dashboard_resource",
    "lovelace/resources/delete": "ha_config_delete_dashboard_resource",
    "lovelace/resources/update": "ha_config_set_dashboard_resource",
    "config/area_registry/delete": "ha_remove_area_or_floor",
    "config/area_registry/update": "ha_set_area_or_floor",
    "config/device_registry/update": "ha_set_device",
    "config/device_registry/remove": "ha_remove_device",
    "config/device_registry/remove_config_entry": "ha_remove_device",
    "config/entity_registry/update": "ha_set_entity",
    "config/entity_registry/remove": "ha_remove_entity",
    "config/floor_registry/create": "ha_set_area_or_floor",
    "config/floor_registry/delete": "ha_remove_area_or_floor",
    "config/floor_registry/update": "ha_set_area_or_floor",
    "config/label_registry/create": "ha_config_set_label",
    "config/label_registry/delete": "ha_config_remove_label",
    "config/label_registry/update": "ha_config_set_label",
    "config/category_registry/create": "ha_config_set_category",
    "config/category_registry/delete": "ha_config_remove_category",
    "config/category_registry/update": "ha_config_set_category",
}


# WebSocket commands that mint, list or revoke credentials, or manage users and
# their passwords (`auth/long_lived_access_token` answers with a brand-new
# long-lived token in plain text). A raw escape hatch has no use case that
# needs them, and their replies would land verbatim in the model context and its
# transcript. Matched by prefix so a credential command added to HA Core later
# is refused by default; `auth/current_user` (whoami) is the one read that stays
# open.
_CREDENTIAL_WS_PREFIXES: tuple[str, ...] = (
    "auth/",
    "config/auth/",
    "config/auth_provider/",
)
_CREDENTIAL_WS_ALLOWED: frozenset[str] = frozenset({"auth/current_user"})
# Supervisor endpoints reachable through Core's `supervisor/api` relay with the
# same effect: `/auth/*` lists users and resets their passwords, and
# `/os/ssh/authorized_keys` adds a host SSH key. Each covers its subtree.
_CREDENTIAL_SUPERVISOR_ENDPOINTS: tuple[str, ...] = (
    "/auth",
    "/os/ssh/authorized_keys",
)


def normalized_path(path: str) -> str:
    """Fold percent-escapes, ``//``, ``.`` and ``..`` so an equivalent spelling
    cannot slip past (HTTP clients decode ``%62ackups`` to ``backups``).

    Leading slashes are stripped first: POSIX normpath keeps exactly two.
    """
    decoded = urllib.parse.unquote(path.split("?", 1)[0])
    stripped = decoded.strip().lower().lstrip("/")
    return posixpath.normpath("/" + stripped)


def supervisor_path(endpoint: str) -> str:
    """``normalized_path`` of a Supervisor endpoint, with the ``/v2`` mount folded off.

    Supervisor mounts the same handlers again under ``/v2`` when its
    supervisor_v2_api feature flag is on (its own security middleware matches
    both with ``^(?:/v2)?``), and the flag itself can be switched on through
    ``supervisor/api``. Every guard on a Supervisor path classifies this form.
    """
    path = normalized_path(endpoint)
    if path == "/v2" or path.startswith("/v2/"):
        path = path[3:] or "/"
    return path


def is_credential_ws_command(
    command: str, params: Mapping[str, Any] | None = None
) -> bool:
    """True when ``command`` (with its message ``params``) mints, lists or
    revokes credentials, manages users, or adds host SSH keys."""
    normalized = command.strip().lower()
    if normalized == "supervisor/api":
        endpoint = (params or {}).get("endpoint")
        if not isinstance(endpoint, str):
            return False
        path = supervisor_path(endpoint)
        return any(
            path == root or path.startswith(root + "/")
            for root in _CREDENTIAL_SUPERVISOR_ENDPOINTS
        )
    if normalized in _CREDENTIAL_WS_ALLOWED:
        return False
    return normalized.startswith(_CREDENTIAL_WS_PREFIXES)


# ha_mcp_tools commands Code Mode may not send, with what to use instead. The
# component's reads stay reachable, and its call_service bridges refuse the
# ha_mcp_tools domain themselves.
_COMPONENT_PRIVILEGED_COMMANDS: dict[str, str] = {
    f"{COMPONENT_DOMAIN}/server_entry_update": (
        "Install the component version you want (a Marketplace download or a "
        "manual copy), then restart Home Assistant."
    ),
    f"{COMPONENT_DOMAIN}/oauth_callbacks_update": (
        "The OAuth callback allowlist is the administrator's to change; ask the user."
    ),
}
_FILE_TOOLS_ALTERNATIVE = (
    "Use the file tools through call_tool: ha_list_files, ha_read_file, "
    "ha_write_file, ha_delete_file or ha_config_set_yaml."
)


def router_without_credentials(info: Any) -> Any:
    """One ``otbr/info`` border router without its active dataset, which holds
    the Thread network key and PSKc."""
    if not isinstance(info, dict):
        return info
    return {k: v for k, v in info.items() if k != "active_dataset_tlvs"}


class WsRefusal(NamedTuple):
    """Why a raw WebSocket surface refuses a command, and what to do instead."""

    message: str
    suggestions: list[str]
    parameter: str = "ws_command"

    def as_text(self) -> str:
        return " ".join([self.message, *self.suggestions])


_POLICY_REFUSAL_SUGGESTIONS: list[str] = [
    (
        "This is a fixed policy refusal, not an input error: no other spelling, "
        "parameter or ha-mcp tool sends it."
    ),
    (
        "Ask the user to make the change in the Home Assistant UI (Profile > "
        "Security for tokens, Settings > People for users and passwords)."
    ),
]


def component_service_refusal(rest_path: str) -> str | None:
    """Why a raw REST call to an ``ha_mcp_tools`` service is refused, or ``None``.

    ``rest_path`` is relative to ``/api/``. It is decoded as Core's router
    decodes it, so no spelling of the domain reaches the service.
    """
    parts = normalized_path(rest_path).split("/")
    if len(parts) > 2 and parts[1] == "services" and is_component_domain(parts[2]):
        return (
            "Service calls to the ha_mcp_tools component are blocked from the "
            f"sandbox. {_FILE_TOOLS_ALTERNATIVE}"
        )
    return None


def raw_ws_refusal(
    command: str,
    params: Mapping[str, Any] | None = None,
    *,
    sandbox: bool = False,
) -> WsRefusal | None:
    """Why a raw WebSocket surface refuses ``command``, or ``None`` to send it.

    One rule set for ha_call_service's ``ws_command`` (``sandbox=False``) and the
    Code Mode ``ws_send`` bridge (``sandbox=True``), worded for each surface;
    only the sandbox refuses ``config/core/update``.
    ``params`` are the message fields besides ``type``; ``supervisor/api`` is
    judged by its ``endpoint``, and fields carrying a redaction placeholder are
    refused for any command.
    """
    lowered = command.strip().lower()
    if sandbox and lowered == "config/core/update":
        return WsRefusal(
            f"WebSocket command {command!r} is blocked from the sandbox.",
            ["Use ha_call_service(ws_command='config/core/update') via call_tool."],
        )
    if alternative := _COMPONENT_PRIVILEGED_COMMANDS.get(lowered):
        return WsRefusal(f"WebSocket command {command!r} is refused.", [alternative])
    if lowered == "call_service" and is_component_domain((params or {}).get("domain")):
        return WsRefusal(
            "A call_service frame for the ha_mcp_tools domain is refused.",
            [_FILE_TOOLS_ALTERNATIVE],
        )
    if tool := BLOCKED_WS_WRITE_COMMANDS.get(lowered):
        if sandbox:
            return WsRefusal(
                f"WebSocket command {command!r} is blocked from the sandbox.",
                [f"Use {tool} via call_tool so validation runs."],
            )
        return WsRefusal(
            f"ws_command '{command}' mutates persistent state that a "
            "dedicated tool guards with backups and conflict checks.",
            [f"Use {tool} instead."],
        )
    if is_credential_ws_command(command, params):
        return WsRefusal(
            f"WebSocket command {command!r} is refused by policy: it mints, "
            "lists or revokes credentials, manages users, or adds host SSH keys.",
            list(_POLICY_REFUSAL_SUGGESTIONS),
        )
    return redacted_values_refusal(params)


def redacted_values_refusal(params: Mapping[str, Any] | None) -> WsRefusal | None:
    """Refuse command data carrying a redaction placeholder, flag on or off.

    Home Assistant would store the placeholder over the real value, such as
    the backup encryption key.
    """
    paths = sentinel_option_keys(dict(params or {}))
    if not paths:
        return None
    return WsRefusal(
        "data carries redaction placeholders at: "
        f"{', '.join(paths)}. Home Assistant would store them over the real values.",
        [
            (
                "Send the real values, or leave those fields out where the command "
                "keeps the stored value of a field it does not name, as "
                "backup/config/update does."
            )
        ],
        "data",
    )


def refuse_redacted_values(
    params: Mapping[str, Any] | None, context: dict[str, Any] | None = None
) -> None:
    """Raise ``redacted_values_refusal`` as the tool's error."""
    if refusal := redacted_values_refusal(params):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                refusal.message,
                context=context,
                suggestions=refusal.suggestions,
            )
        )


async def core_repairs(client: Any, *, include_ignored: bool) -> dict[str, Any] | None:
    """Core's own ``repairs__get_issues`` answer, called in process through the
    component's ``llm_tool_call``: ``{"issues": [...], "warnings": [...]}`` with
    the title and description Core translates and, for a statistics repair,
    ``statistics_issue`` (``add_statistics_issues``), or ``{"error": text}`` for
    what Core's tool raised. ``None`` when no component answers, as for
    ``ask_component``; any other reply is ``component_failed``, which raises
    unless the legacy fallback is on, and then this is ``None`` too.
    """
    from .component_api import ask_component, component_failed

    reply = await ask_component(
        client,
        "llm_tool_call",
        api="homeassistant",  # Core's llm.LLM_API_HOME_ASSISTANT
        tool="repairs__get_issues",
        args={"include_ignored": include_ignored},
    )
    match reply:
        case None:
            return None
        case {"result": {"data": {"issues": list() as issues}, "error": False}}:
            return {
                "issues": issues,
                "warnings": await add_statistics_issues(client, issues),
            }
        case {"raised": {"error": kind, **rest}}:
            return {"error": str(rest.get("error_text", kind))}
    component_failed("ha_mcp_tools/llm_tool_call", "answered without Core's repairs")
    return None


async def core_config(client: Any) -> dict[str, Any] | None:
    """Core's own ``config__get_core_config`` answer, called in process through
    the component's ``llm_tool_call``: the core config with the internal and
    external URL Home Assistant uses, or ``{"error": text}`` for what Core's
    tool raised. ``None`` when no component answers, as for ``core_repairs``;
    any other reply is ``component_failed``.
    """
    from .component_api import ask_component, component_failed

    reply = await ask_component(
        client,
        "llm_tool_call",
        api="homeassistant",  # Core's llm.LLM_API_HOME_ASSISTANT
        tool="config__get_core_config",
        args={},
    )
    match reply:
        case None:
            return None
        case {"result": {"data": {"result": dict() as config}, "error": False}}:
            return config
        case {"raised": {"error": kind, **rest}}:
            return {"error": str(rest.get("error_text", kind))}
    component_failed("ha_mcp_tools/llm_tool_call", "answered without Core's config")
    return None


async def add_statistics_issues(client: Any, issues: list[dict[str, Any]]) -> list[str]:
    """Give each of Core's statistics repairs ``statistics_issue``: the
    frontend's title, text, description and fixes for it, read through the
    component, which knows Core's pattern for them, when any repair is listed.
    Each fix is the ``ha_manage_logs`` call that sends the dialog's command.
    Returns the warning of a frontend that lacks the dialogs; a component that
    fails is the tool's error.
    """
    from .core_contract import statistics_issues

    if not issues:
        return []
    listing = await statistics_issues(client, [i["issue_id"] for i in issues])
    if listing["status"] != "available":
        return [listing["reason"]]
    for issue in issues:
        if found := listing["issues"].get(issue["issue_id"]):
            fixes = [{"tool": "ha_manage_logs", **fix} for fix in found["fixes"]]
            issue["statistics_issue"] = found | {"fixes": fixes}
    return []


def filter_active_repairs(
    issues: list[dict[str, Any]], *, include_dismissed: bool = False
) -> list[dict[str, Any]]:
    """Drop user-dismissed repairs unless ``include_dismissed`` is set.

    HA's `repairs/list_issues` returns both active and ignored repairs (the
    Repairs UI hides ignored ones by default). Mirror that UI default so
    overview / system-health responses don't surface repairs the user has
    already dismissed.
    """
    if include_dismissed:
        return list(issues)
    return [r for r in issues if not r.get("ignored")]


@no_component_only
async def frozen_repairs(
    client: Any, all_issues: list[dict[str, Any]], *, include_dismissed: bool
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """The frozen no-component route's repairs: Core's ``repairs/list_issues``
    rows through ``filter_active_repairs``, how many of them it left out, and,
    when any are left, the warning that they carry no title or description.
    """
    from .component_advice import component_unusable_warning
    from .component_api import get_component_caps

    issues = filter_active_repairs(all_issues, include_dismissed=include_dismissed)
    warnings = []
    if issues:
        caps = await get_component_caps(client)
        warnings.append(
            component_unusable_warning(caps, "repairs carry no title or description")
        )
    return issues, len(all_issues) - len(issues), warnings


def normalize_log_level(level: Any) -> str | None:
    """The name of a log level given as a number or a string.

    A number without a name of its own is ``Level <number>``; a string comes back
    trimmed and in uppercase, known or not. ``None`` for a blank string and for
    any other type.
    """
    if isinstance(level, bool):  # bool is an int subclass — reject explicitly
        return None
    if isinstance(level, int):
        return logging.getLevelName(level)
    if isinstance(level, str):
        stripped = level.strip().upper()
        if not stripped:
            return None
        return stripped
    return None


async def get_logger_levels(client: Any, warnings: list[str]) -> dict[str, int]:
    """Fetch current HA integration log levels via the ``logger/log_info`` WS command.

    Returns the numeric level Home Assistant sent per domain (e.g. ``"mqtt"``).

    Best-effort enrichment: returns an empty dict on connection/IO failures.
    An empty map alone cannot say whether Home Assistant reports no levels or
    whether nobody could ask, so a failure adds a line to ``warnings`` (#1947).
    Programming errors are not suppressed — they surface as bugs during
    development/CI.
    """
    try:
        result = await client.send_websocket_message({"type": "logger/log_info"})
    except (
        HomeAssistantConnectionError,
        HomeAssistantAPIError,
        HomeAssistantAuthError,
        TimeoutError,
        OSError,
    ) as exc:
        logger.debug("logger/log_info fetch failed: %s", exc)
        warnings.append(f"log levels unavailable: {exc}")
        return {}

    if not isinstance(result, dict) or not result.get("success"):
        warnings.append("log levels unavailable: logger/log_info failed")
        return {}

    return {row["domain"]: row["level"] for row in result["result"]}


def add_log_level(target: dict[str, Any], domain: Any, levels: dict[str, int]) -> None:
    """Put ``domain``'s level from :func:`get_logger_levels` on ``target``; a
    domain Home Assistant reports no level for gets neither field."""
    if (level := levels.get(domain)) is not None:
        target["log_level"] = logging.getLevelName(level)
        target["log_level_raw"] = level


def merge_visibility_warnings(
    response: dict[str, Any], warnings: list[str]
) -> dict[str, Any]:
    """Attach ``warnings`` to a tool response's top-level ``warnings`` list
    (create-or-extend). Returns ``response`` for ``return`` composition."""
    if warnings:
        response.setdefault("warnings", []).extend(warnings)
    return response


async def list_visible_registry_ids(client: Any, domain: str) -> list[str]:
    """Best-effort list of up to 10 visible ``domain`` entity IDs from the registry.

    Populates the ``available_*_ids`` hint of a RESOURCE_NOT_FOUND error.
    Ids the enforce-mode outbound scan matches are dropped so the hint
    neither leaks a hidden ID nor trips the outbound scan. Returns an empty list
    on any failure: the caller treats absence as "no IDs to report" rather than
    failing the structured error raise. The cap lives here so a new call site
    can't bloat the error payload.
    """
    from ..visibility.enforcement import active_hidden_matcher

    try:
        result = await client.send_websocket_message(
            {"type": "config/entity_registry/list"}
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("Failed to list %s entity_ids from registry: %s", domain, e)
        return []
    entries = result.get("result", []) if isinstance(result, dict) else result
    if not isinstance(entries, list):
        return []
    # The matcher also covers ``script.<hidden storage key>``, which another
    # script's entity_id can be.
    hidden = await active_hidden_matcher(client)
    prefix = f"{domain}."
    return [
        entity_id
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entity_id := entry.get("entity_id"), str)
        and entity_id.startswith(prefix)
        and not (hidden and hidden.embeds(entity_id))
    ][:10]
