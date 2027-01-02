"""What a failed dashboard read or lookup means.

Core answers ``config_not_found`` for two causes
(``homeassistant/components/lovelace/websocket.py``, ``_handle_errors``): an
identifier it does not know ("Unknown config specified: <url_path>") and a
dashboard it holds but has no config for ("No config found."), which the
frontend shows as its generated default view. The second comes from Core's
``ConfigNotFound`` (``lovelace/dashboard.py``): a storage dashboard with nothing
saved, a YAML dashboard whose file is missing, or any storage dashboard in
recovery mode. The code alone cannot tell the causes apart, so under that code
the message does (``error_wording``). If HA rewords either string, the lazy
resolve stops firing and an empty dashboard reads as a failure.
"""

from __future__ import annotations

from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.exceptions import HomeAssistantCommandError
from ..error_wording import dashboard_has_no_config, dashboard_unknown
from ..errors import ErrorCode
from .core_refusals import raise_core_refusal, refusal_code
from .helpers import extract_tool_error_message, tool_error_ha_code

CONFIG_NOT_FOUND_CODE = "config_not_found"
DASHBOARD_FETCH_FAILED = "Dashboard fetch failed"

NO_STORED_CONFIG_NOTE = (
    "Home Assistant has no config for this dashboard (a built-in dashboard, a "
    "storage dashboard with nothing saved yet, a YAML dashboard whose file is "
    "missing, or recovery mode), so the frontend shows its generated default view."
)


def is_unknown_dashboard(error_msg: str) -> bool:
    """Whether Core rejected the identifier itself (the lazy-resolve trigger)."""
    return dashboard_unknown(error_msg)


def config_not_found(refusal: HomeAssistantCommandError) -> bool:
    return refusal.code == CONFIG_NOT_FOUND_CODE


def no_stored_config(refusal: HomeAssistantCommandError) -> bool:
    """Only differentiate the two causes once Core reports config_not_found."""
    return config_not_found(refusal) and dashboard_has_no_config(str(refusal))


def is_no_stored_config_error(exc: Exception) -> bool:
    """Whether ``_get_dashboard_config_internal``'s failure means no config."""
    if (
        not isinstance(exc, ToolError)
        or tool_error_ha_code(exc) != CONFIG_NOT_FOUND_CODE
    ):
        return False
    message = extract_tool_error_message(exc)
    return dashboard_has_no_config(message.removeprefix(f"{DASHBOARD_FETCH_FAILED}: "))


def read_failure_code(refusal: HomeAssistantCommandError) -> ErrorCode:
    """The code for Core's own (call after the lazy resolve), except a
    ``config_not_found`` that does not name the identifier unknown: that
    dashboard exists, so it is SERVICE_CALL_FAILED."""
    if config_not_found(refusal) and not is_unknown_dashboard(str(refusal)):
        return ErrorCode.SERVICE_CALL_FAILED
    return refusal_code(refusal)


DASHBOARD_LIST_SUGGESTION = (
    "Use ha_config_get_dashboard(list_only=True) to see available dashboards"
)


async def raise_delete_refusal(
    client: Any,
    url_path: str,
    refusal: HomeAssistantCommandError,
    listed: dict[str, Any] | None,
) -> NoReturn:
    """Raise Core's refusal of a dashboard delete. ``listed`` is the row Core
    lists for ``url_path`` without a collection id: its ``mode`` says how the
    dashboard is defined, so the refusal points to its YAML entry, in the file
    Core's loader read it from."""
    from .tools_yaml_read import _find_yaml_key_files

    context: dict[str, Any] = {"action": "delete", "url_path": url_path}
    suggestions = [DASHBOARD_LIST_SUGGESTION]
    if listed is not None:
        context["mode"] = listed.get("mode")
        yaml_path = f"lovelace.dashboards.{url_path}"
        found = await _find_yaml_key_files(client, "*", yaml_path)
        listing = f"Home Assistant lists '{url_path}' with mode '{listed.get('mode')}'"
        suggestions.insert(
            0,
            f"{listing}: remove its entry with ha_config_set_yaml(file="
            f"'{found[0]}', yaml_path='{yaml_path}', action='remove')"
            if found
            else f"{listing}, from a YAML file ha-mcp could not find: remove "
            f"its {yaml_path} entry from the file that declares it",
        )
    raise_core_refusal("Failed to delete dashboard", refusal, context, suggestions)
