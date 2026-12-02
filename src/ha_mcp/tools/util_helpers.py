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
from ..redaction import sentinel_option_keys
from .config_entry_flow import COMPONENT_DOMAIN, is_component_domain
from .helpers import core_error_message

logger = logging.getLogger(__name__)

# Mapping from service name to the expected resulting primary state. The single
# source of truth (imported by both ``tools_service`` and ``device_control``): it
# is the confirmation HINT the server hands the component's ``call_service`` /
# ``bulk_call_service`` capability so the component confirms only on REACHING that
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
# registry invariant checks), or that have no escape-hatch-appropriate use case
# (`config/core/update` rewrites the installation's location/timezone/currency/
# lat-long). Both raw WebSocket surfaces enforce it through `raw_ws_refusal()`
# below, so they stay in lockstep. Registry deletion on HA Core is `remove`
# (not `delete`) for devices and entities; ha_remove_device / ha_remove_entity
# emit it. Device `remove_config_entry` stays blocked: Core keeps it as a
# deprecated alias of `remove` until 2027.9.
BLOCKED_WS_WRITE_COMMANDS: frozenset[str] = frozenset(
    {
        "config/core/update",
        "lovelace/config/save",
        "ha_mcp_tools/dashboard_edit",
        "lovelace/dashboards/create",
        "lovelace/dashboards/delete",
        "lovelace/dashboards/update",
        # Resource writes carry the same wrapping-tool validation as the
        # dashboard commands above -- auto-backup, the #1072 HA-config-YAML
        # misroute rejection, the inline size cap, and the data:-URL routing
        # guard all live in ha_config_set_dashboard_resource (#2060).
        "lovelace/resources/create",
        "lovelace/resources/delete",
        "lovelace/resources/update",
        "config/area_registry/delete",
        "config/area_registry/disable",
        "config/area_registry/update",
        "config/device_registry/delete",
        "config/device_registry/disable",
        "config/device_registry/update",
        "config/device_registry/remove",
        "config/device_registry/remove_config_entry",
        "config/entity_registry/delete",
        "config/entity_registry/disable",
        "config/entity_registry/update",
        "config/entity_registry/remove",
        "config/floor_registry/create",
        "config/floor_registry/delete",
        "config/floor_registry/update",
        "config/label_registry/create",
        "config/label_registry/delete",
        "config/label_registry/update",
        "config/category_registry/create",
        "config/category_registry/delete",
        "config/category_registry/update",
    }
)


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


# WebSocket commands that stream events or reply in two phases (an initial ack
# then the real payload as a follow-up event) rather than resolving to a single
# terminal result. The ws_command of ha_call_service and ha_set_integration
# only sends one-shot request/response commands, so these are rejected: the
# "subscribe" substring catches subscription commands, and the set names known
# two-phase / streaming commands whose names don't contain "subscribe". The set
# is a floor, not an exhaustive list -- HA's WS command naming isn't consistent
# enough for a name check alone to be fully reliable.
_WS_COMMAND_EVENT_BLOCKLIST = frozenset(
    {
        "render_template",  # event-based; use ha_eval_template instead
        "system_health/info",  # two-phase (see tools_system._fetch_health_info)
        "assist_pipeline/run",  # streams pipeline events
        "zwave_js/backup_nvm",  # the backup arrives as an event before the answer
    }
)

# Substrings that mark a WS command as streaming / subscription-based even when
# its name isn't in the blocklist above. Such commands ack once and then push
# follow-up events on the same id; a one-shot send_command returns the ack
# and, without _release_subscription, leaks the subscription. "subscribe"
# covers subscribe_* and */subscribe;
# "stream" covers history/stream, logbook/event_stream, camera/stream, ...;
# "start_preview" covers template/start_preview and the config-flow preview family.
_WS_STREAMING_SUBSTRINGS = ("subscribe", "stream", "start_preview")


# ha_mcp_tools commands Code Mode may not send, with what to use instead. The
# component's reads stay reachable, and its call_service bridges refuse the
# ha_mcp_tools domain themselves.
_COMPONENT_PRIVILEGED_COMMANDS: dict[str, str] = {
    f"{COMPONENT_DOMAIN}/server_entry_update": (
        "Change the server build with ha_dev_manage_server(action='update_source') "
        "in developer mode."
    ),
    f"{COMPONENT_DOMAIN}/oauth_callbacks_update": (
        "The OAuth callback allowlist is the administrator's to change; ask the user."
    ),
}
_FILE_TOOLS_ALTERNATIVE = (
    "Use the file tools through call_tool: ha_list_files, ha_read_file, "
    "ha_write_file, ha_delete_file or ha_config_set_yaml."
)


def is_streaming_ws_command(command_type: str) -> bool:
    """Return True for subscription / streaming / two-phase WS commands."""
    lowered = command_type.lower()
    if lowered in _WS_COMMAND_EVENT_BLOCKLIST:
        return True
    return any(sub in lowered for sub in _WS_STREAMING_SUBSTRINGS)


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
    Code Mode ``ws_send`` bridge (``sandbox=True``), worded for each surface.
    ``params`` are the message fields besides ``type``; ``supervisor/api`` is
    judged by its ``endpoint``, and fields carrying a redaction placeholder are
    refused for any command.
    """
    lowered = command.strip().lower()
    if alternative := _COMPONENT_PRIVILEGED_COMMANDS.get(lowered):
        return WsRefusal(f"WebSocket command {command!r} is refused.", [alternative])
    if lowered == "call_service" and is_component_domain((params or {}).get("domain")):
        return WsRefusal(
            "A call_service frame for the ha_mcp_tools domain is refused.",
            [_FILE_TOOLS_ALTERNATIVE],
        )
    if lowered in BLOCKED_WS_WRITE_COMMANDS:
        if sandbox:
            return WsRefusal(
                f"WebSocket command {command!r} is blocked from the sandbox.",
                [
                    "Use the corresponding wrapping tool via call_tool (e.g. "
                    "ha_config_set_dashboard, ha_set_area_or_floor, "
                    "ha_set_device, ha_set_entity) so validation runs."
                ],
            )
        return WsRefusal(
            f"ws_command '{command}' mutates persistent state that a "
            "dedicated tool guards with backups and conflict checks.",
            [
                "Use the corresponding ha-mcp tool (e.g. ha_config_set_dashboard, "
                "ha_set_area_or_floor, ha_remove_entity) instead."
            ],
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
            "Send the real values, or leave those fields out where the command "
            "keeps the stored value of a field it does not name, as "
            "backup/config/update does."
        ],
        "data",
    )


# Fields surfaced from each repair issue. Includes `ignored` / `dismissed_version`
# so callers can distinguish active vs. user-dismissed repairs when both are
# returned (e.g., `include_dismissed_repairs=True`).
_REPAIR_PROJECTION_FIELDS = (
    "issue_id",
    "domain",
    "severity",
    "translation_key",
    "ignored",
    "dismissed_version",
    "is_fixable",
    "breaks_in_ha_version",
    "created",
    "issue_domain",
)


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


def project_repair_fields(issue: dict[str, Any]) -> dict[str, Any]:
    """Project a repair issue dict to the public-facing field subset.

    Drops verbose fields (`translation_placeholders`, `learn_more_url`) to
    keep overview payloads compact.
    """
    return {k: issue[k] for k in _REPAIR_PROJECTION_FIELDS if k in issue}


# Python logging numeric-level → canonical level name.
# Mirrors the values in HA's LOGSEVERITY constant (components/logger/const.py).
_LOG_LEVEL_NAMES: dict[int, str] = {
    0: "NOTSET",
    10: "DEBUG",
    20: "INFO",
    30: "WARNING",
    40: "ERROR",
    50: "CRITICAL",
}


def normalize_log_level(level: Any) -> str | None:
    """Normalize a numeric or string log level to its canonical uppercase name.

    Returns None if the value can't be recognized as a log level.
    """
    if isinstance(level, bool):  # bool is an int subclass — reject explicitly
        return None
    if isinstance(level, int):
        return _LOG_LEVEL_NAMES.get(level, f"LEVEL_{level}")
    if isinstance(level, str):
        stripped = level.strip().upper()
        if not stripped:
            return None
        return stripped
    return None


async def get_logger_levels(
    client: Any, warnings: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """Fetch current HA integration log levels via the ``logger/log_info`` WS command.

    Returns a mapping of integration domain (e.g. ``"mqtt"``) to a dict with:

    - ``name``: canonical level name (``"DEBUG"``, ``"INFO"``, ``"WARNING"``,
      ``"ERROR"``, ``"CRITICAL"``, ``"NOTSET"``, or ``"LEVEL_<n>"`` for
      non-standard ints).
    - ``raw``: the original numeric level (``int``) when HA returned an int,
      otherwise ``None`` (e.g. when the level was already provided as a string).

    Best-effort enrichment: returns an empty dict on connection/IO failures.
    An empty map alone cannot say whether Home Assistant has no custom levels
    or whether nobody could ask, so a caller that passes ``warnings`` gets a
    line on failure and can report UNKNOWN instead of claiming DEFAULT (#1947).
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
        if warnings is not None:
            warnings.append(f"log levels unavailable: {exc}")
        return {}

    if not isinstance(result, dict) or not result.get("success"):
        if warnings is not None:
            warnings.append("log levels unavailable: logger/log_info failed")
        return {}

    entries = result.get("result", [])
    if not isinstance(entries, list):
        return {}

    levels: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        domain = entry.get("domain")
        if not isinstance(domain, str) or not domain:
            continue
        raw_level = entry.get("level")
        name = normalize_log_level(raw_level)
        if name is None:
            continue
        levels[domain] = {
            "name": name,
            "raw": raw_level
            if isinstance(raw_level, int) and not isinstance(raw_level, bool)
            else None,
        }
    return levels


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
