"""Tool configuration and security policy diagnostics for the issue report."""

import logging
from typing import Any

from pydantic import ValidationError

from ..config import Settings
from ..policy_status import policies_failsafe
from ..settings_ui import _persistence
from ..settings_ui._tools_meta import ignored_disabled_tools, tool_config_warnings
from ..tool_catalog import current_catalog_mode

logger = logging.getLogger(__name__)

_CONFIG_TOGGLE_FIELDS: tuple[str, ...] = (
    "enable_beta_features",
    "read_only_mode",
    "legacy_component_fallback",
    "enable_tool_security_policies",
    "enable_websocket",
    "enable_dashboard_partial_tools",
    "enable_tool_search",
    "tool_search_max_results",
    "enable_yaml_config_editing",
    "enable_filesystem_tools",
    "enable_code_mode",
    "enabled_tool_modules",
    "enable_snapshot_actions",
    "backup_read_only",
    "enable_settings_transfer_actions",
)


def collect_config_toggles(settings: Settings) -> dict[str, Any]:
    """Capture settings and the same requested tool states used at startup."""
    toggles = {
        field: value
        for field in _CONFIG_TOGGLE_FIELDS
        if (value := getattr(settings, field, None)) is not None
    }
    # Preserve the existing environment-seed counters for report consumers.
    for field in ("disabled_tools", "pinned_tools"):
        raw = getattr(settings, field, "") or ""
        toggles[f"{field}_count"] = len(
            [item for item in raw.split(",") if item.strip()]
        )

    # Presence only: the text is the owner's and may be personal.
    custom = getattr(settings, "custom_instructions", "")
    toggles["custom_instructions_set"] = bool(
        isinstance(custom, str) and custom.strip()
    )

    # The catalog this connection serves; its URL can override enable_tool_search.
    toggles["connection_catalog"] = current_catalog_mode()
    toggles.update(_tool_config_diagnostics(settings))
    return toggles


def _tool_config_diagnostics(settings: Settings) -> dict[str, Any]:
    """Keep unreadable tool states distinct from a confirmed empty disable list."""
    try:
        config = _persistence.effective_tool_config(settings)
        states = config.get("tools", {})
        if not isinstance(states, dict):
            raise TypeError("tools must be a state mapping")
        ignored = ignored_disabled_tools(config, settings)
        requested_count = sum(state == "disabled" for state in states.values())
        return {
            "tool_config_status": "available",
            "requested_disabled_tools_count": requested_count,
            "effective_disabled_tools_count": requested_count - len(ignored),
            "ignored_disabled_tools": ignored,
            "tool_config_warnings": tool_config_warnings(config, settings),
        }
    except Exception as exc:
        logger.exception("Failed to collect tool configuration diagnostics")
        return {
            "tool_config_status": f"unavailable ({type(exc).__name__})",
            "requested_disabled_tools_count": None,
            "effective_disabled_tools_count": None,
            "ignored_disabled_tools": None,
            "tool_config_warnings": None,
        }


def tool_policy_summary(server: Any, enabled: bool | None) -> str:
    """Describe the stored tool security policy and whether it is in force.

    ``enabled`` is the policy switch, None where the settings cannot be read.
    The switch alone is not enough: with policies that failed to load, every
    call needs approval and the stored rules are not used.
    """
    failsafe = policies_failsafe(server)
    if enabled is None:
        state = "switch unreadable"
    elif enabled:
        state = "failsafe mode" if failsafe else "active"
    else:
        state = "switched off"
    if failsafe:
        state += " (failed to load)"
    return f"{_stored_policy_summary()}, {state}"


def _stored_policy_summary() -> str:
    """Describe the stored tool security policy in one line, best-effort."""
    from ..policy.persistence import load_policy
    from ..utils.data_paths import get_data_dir

    try:
        policy = load_policy(get_data_dir())
    except Exception as e:  # noqa: BLE001
        logger.warning("Tool policy probe failed: %s (%s)", e, type(e).__name__)
        # load_policy's message can quote rule contents, so only its kind
        # reaches the report.
        if isinstance(e.__cause__, ValidationError):
            return "unreadable (schema validation failed)"
        if isinstance(e.__cause__, ValueError):  # the JSON or its encoding
            return "unreadable (invalid JSON)"
        return f"unreadable ({type(e).__name__})"
    count = len(policy.rules)
    rules = "1 rule" if count == 1 else f"{count} rules"
    return f"{rules}, rule_effect={policy.rule_effect}"
