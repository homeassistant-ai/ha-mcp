"""Input-validation rejections for config writes (issue #2649).

These are HA-MCP's own checks, not Core rules. The tools send each config as
written; Core validates it and stores it in its own form, which the get tool
returns verbatim. Kept out of tools_config_automations.py so that file stays
under its module-size baseline. The helpers raise through ``raise_tool_error``
and carry no client or Home Assistant dependency.
"""

from __future__ import annotations

from typing import Any

from ..errors import ErrorCode, create_error_response
from .helpers import raise_tool_error

# Guidance reused wherever the runtime-only ``enabled`` key folds into
# another rejection.
ENABLED_MISPLACED_GUIDANCE = (
    "'enabled' is a runtime-only tool parameter, not a valid automation "
    "config key — pass it to ha_config_set_automation as enabled=True/False "
    "instead of putting it in config."
)
ENABLED_REMOVE_SUGGESTION = (
    "Remove 'enabled' from config and pass enabled=True or False "
    "to ha_config_set_automation"
)
ENABLED_UNCHANGED_SUGGESTION = (
    "Use enabled=None to leave the current runtime state unchanged"
)


def config_has_enabled(config: Any) -> bool:
    """Whether a config body carries the runtime-only ``enabled`` key."""
    return isinstance(config, dict) and "enabled" in config


def reject_enabled_in_config(config_dict: dict[str, Any]) -> None:
    """Raise when the runtime-only ``enabled`` key sits inside the config."""
    if not config_has_enabled(config_dict):
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            "'enabled' is a runtime-only tool parameter, not a valid "
            "automation config key",
            suggestions=[ENABLED_REMOVE_SUGGESTION, ENABLED_UNCHANGED_SUGGESTION],
            context={"action": "set", "invalid_key": "enabled"},
        )
    )
