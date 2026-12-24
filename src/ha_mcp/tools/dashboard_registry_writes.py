"""What Home Assistant keeps about a dashboard beside its config.

The dashboard's row (``lovelace/dashboards/*``), a built-in panel's sidebar
settings (``frontend/update_panel``), the default dashboard and the built-in
Overview's display preferences (``frontend/*_system_data``, keys ``core`` and
``home``). Each write is the command Home Assistant's own dashboard settings
send, and each answer and refusal is Core's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantError
from ..error_wording import hyphen_refused, hyphenated_url_path
from ..errors import ErrorCode, create_error_response
from .component_api import UNKNOWN_COMMAND_CODE
from .helpers import (
    core_error_message,
    extract_tool_error_message,
    raise_core_refusal,
    raise_tool_error,
    ws_failure_code,
)

# The built-in Overview: its panel, and the frontend system data key that
# holds its display preferences.
OVERVIEW = "home"
_SINGLE_WORD_HINT = (
    "Pass allow_single_word=True, which Home Assistant accepts for a path "
    "without a hyphen"
)
_OWN_DASHBOARD_HINT = (
    "Create a dashboard under its own url_path; set_default=True makes it the "
    "default dashboard"
)
_PREFERENCES_HINT = (
    "Change what the built-in Overview shows with "
    "ha_config_set_dashboard(url_path='home', overview_preferences=...)"
)
_NO_STORAGE_ID = (
    "Metadata fields were provided but could not be applied: "
    "dashboard has no storage ID (likely the built-in default dashboard)."
)


@dataclass(frozen=True, kw_only=True)
class DashboardMetadata:
    """The sidebar settings a call asks for; None leaves one as it is."""

    title: str | None = None
    # "" clears the stored icon.
    icon: str | None = None
    require_admin: bool | None = None
    show_in_sidebar: bool | None = None
    # A new dashboard's only: whether Core takes a url_path without a hyphen.
    allow_single_word: bool | None = None

    def update_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {
            key: value
            for key, value in (
                ("title", self.title),
                ("require_admin", self.require_admin),
                ("show_in_sidebar", self.show_in_sidebar),
            )
            if value is not None
        }
        if self.icon is not None:
            # Core's schemas accept None and then drop the stored icon.
            fields["icon"] = self.icon or None
        return fields


@dataclass(frozen=True, kw_only=True)
class RegistryOutcome:
    """What the registry step of a set call found and did."""

    dashboard_id: str | None = None
    metadata_updated: bool = False
    warning: str | None = None
    # Core's row for a dashboard this call created.
    created: dict[str, Any] | None = None
    # A built-in panel as Core served it before the call: it has no dashboard
    # config to read back, and no edit backup.
    panel: dict[str, Any] | None = None

    @property
    def existed(self) -> bool:
        """Whether Core already served the url_path before this call."""
        return self.created is None


async def _core(
    client: Any, message: dict[str, Any], what: str, context: dict[str, Any]
) -> Any:
    """Core's result for ``message``; its refusal raised in its own words."""
    reply = await client.send_websocket_message(message)
    if not reply.get("success"):
        raise_core_refusal(what, reply, context)
    return reply.get("result")


async def create_dashboard(
    client: Any, url_path: str, metadata: DashboardMetadata
) -> dict[str, Any]:
    """Create a storage-mode dashboard and return Core's row for it."""
    wanted = {
        "title": metadata.title,
        "icon": metadata.icon or None,
        "require_admin": metadata.require_admin,
        "show_in_sidebar": metadata.show_in_sidebar,
        "allow_single_word": metadata.allow_single_word,
    }
    reply = await client.send_websocket_message(
        {
            "type": "lovelace/dashboards/create",
            "url_path": url_path,
            **{key: value for key, value in wanted.items() if value is not None},
        }
    )
    if not reply.get("success"):
        text = core_error_message(
            (reply.get("error") or {}).get("message")
            if isinstance(reply.get("error"), dict)
            else reply.get("error")
        )
        hyphenated = hyphenated_url_path(text, url_path)
        hints = [f"Try '{hyphenated}' instead"] if hyphenated else []
        if hyphen_refused(text):
            hints.append(_SINGLE_WORD_HINT)
        raise_tool_error(
            create_error_response(
                ws_failure_code(reply),
                text,
                suggestions=hints or None,
                context={"action": "create", "url_path": url_path},
            )
        )
    row = reply.get("result")
    return row if isinstance(row, dict) else {}


async def _panels(client: Any, url_path: str) -> dict[str, Any]:
    """The panels Core serves; none where the ``frontend`` integration, whose
    command this is, is not set up."""
    reply = await client.send_websocket_message({"type": "get_panels"})
    if reply.get("error_code") == UNKNOWN_COMMAND_CODE:
        return {}
    if not reply.get("success"):
        raise_core_refusal(
            "Failed to read Home Assistant's panels",
            reply,
            {"action": "set", "url_path": url_path},
        )
    panels = reply.get("result")
    return panels if isinstance(panels, dict) else {}


async def ensure_dashboard(
    client: Any,
    url_path: str,
    metadata: DashboardMetadata,
    dashboards: list[dict[str, Any]],
    writes_config: bool = False,
) -> RegistryOutcome:
    """Create the dashboard when Core serves nothing at ``url_path``; otherwise
    apply the sidebar settings asked for.

    A dashboard Core lists is updated by its row. A built-in panel (``climate``,
    ``home``...) has no row: its sidebar settings are Core's panel settings. It
    has no config either, so with ``writes_config`` nothing is changed before
    that write is refused.
    """
    fields = metadata.update_fields()
    context = {"action": "update", "url_path": url_path}
    row = next((d for d in dashboards if d.get("url_path") == url_path), None)
    if row is not None or url_path == "lovelace":
        dashboard_id = (row or {}).get("id")
        if not fields:
            return RegistryOutcome(dashboard_id=dashboard_id)
        if dashboard_id is None:
            return RegistryOutcome(warning=_NO_STORAGE_ID)
        await _core(
            client,
            {
                "type": "lovelace/dashboards/update",
                "dashboard_id": dashboard_id,
                **fields,
            },
            "Failed to update dashboard metadata",
            context,
        )
        return RegistryOutcome(dashboard_id=dashboard_id, metadata_updated=True)
    if panel := (await _panels(client, url_path)).get(url_path):
        if writes_config:
            return RegistryOutcome(panel=panel)
        if fields:
            await _core(
                client,
                {"type": "frontend/update_panel", "url_path": url_path, **fields},
                "Failed to update the panel",
                context,
            )
        return RegistryOutcome(metadata_updated=bool(fields), panel=panel)
    created = await create_dashboard(client, url_path, metadata)
    return RegistryOutcome(dashboard_id=created.get("id"), created=created)


async def system_data(client: Any, key: str) -> Any:
    """The frontend system data Core stores under ``key``."""
    result = await _core(
        client,
        {"type": "frontend/get_system_data", "key": key},
        "Failed to read Home Assistant's frontend settings",
        {"key": key},
    )
    return (result or {}).get("value")


async def _save_system_data(client: Any, key: str, value: Any) -> None:
    await _core(
        client,
        {"type": "frontend/set_system_data", "key": key, "value": value},
        "Failed to save Home Assistant's frontend settings",
        {"key": key},
    )


# Each returns the value Core held before and the one it stores now.
_Save = Callable[[Any], Awaitable[tuple[Any, Any]]]


async def _set_default_panel(url_path: str, client: Any) -> tuple[Any, Any]:
    """Make ``url_path`` the default dashboard, as "Set as default" does: one
    field of the ``core`` system data, the rest kept."""
    current = await system_data(client, "core")
    kept = current if isinstance(current, dict) else {}
    await _save_system_data(client, "core", {**kept, "default_panel": url_path})
    return kept.get("default_panel"), url_path


async def _set_overview(preferences: dict[str, Any], client: Any) -> tuple[Any, Any]:
    """Save the built-in Overview's preferences whole, as its editor does."""
    before = await system_data(client, OVERVIEW)
    await _save_system_data(client, OVERVIEW, preferences)
    return before, preferences


async def attach_outcome(
    client: Any,
    result: dict[str, Any],
    url_path: str,
    outcome: RegistryOutcome,
    set_default: bool,
    overview_preferences: dict[str, Any] | None,
) -> list[str]:
    """Add Core's row of a created dashboard as ``dashboard``, and make the
    writes that go to the frontend's settings. ``previous`` holds what this
    call replaced there and in a built-in panel's settings, which edit backups
    do not cover.

    Once a part of the call is stored, a refusal of the rest is a warning;
    those are returned."""
    if outcome.created is not None:
        result["dashboard"] = outcome.created
    previous: dict[str, Any] = {}
    if outcome.panel is not None and outcome.metadata_updated:
        previous["panel"] = outcome.panel
    writes: dict[str, _Save] = {}
    if overview_preferences is not None:
        writes["overview_preferences"] = partial(_set_overview, overview_preferences)
    if set_default:
        writes["default_panel"] = partial(_set_default_panel, url_path)
    stored = not outcome.existed or outcome.metadata_updated or result["config_updated"]
    warnings: list[str] = []
    for key, save in writes.items():
        try:
            previous[key], result[key] = await save(client)
        except (ToolError, HomeAssistantError) as err:
            if not stored:
                raise
            warnings.append(extract_tool_error_message(str(err)))
        else:
            stored = True
    if previous:
        result["previous"] = previous
    return warnings


async def attach_default_panel(client: Any, result: dict[str, Any]) -> None:
    """Add ``default_panel`` to a dashboard listing: the dashboard "Set as
    default" chose, None while Home Assistant uses its own. Left out where the
    ``frontend`` integration, whose command this is, is not set up."""
    reply = await client.send_websocket_message(
        {"type": "frontend/get_system_data", "key": "core"}
    )
    if reply.get("error_code") == UNKNOWN_COMMAND_CODE:
        return
    if not reply.get("success"):
        raise_core_refusal("Failed to read the default dashboard", reply)
    core = (reply.get("result") or {}).get("value")
    result["default_panel"] = (core or {}).get("default_panel")


async def _is_builtin_overview(client: Any) -> bool:
    overview = (await _panels(client, OVERVIEW)).get(OVERVIEW)
    return isinstance(overview, dict) and overview.get("component_name") == OVERVIEW


async def overview_read(client: Any) -> dict[str, Any] | None:
    """The built-in Overview's read: it has no config, only the preferences
    its editor saves. None where ``home`` is not the built-in Overview."""
    if not await _is_builtin_overview(client):
        return None
    return {
        "success": True,
        "action": "get",
        "url_path": OVERVIEW,
        "overview_preferences": await system_data(client, OVERVIEW),
    }


def check_overview_call(url_path: str, writes_config: bool) -> None:
    """Refuse ``overview_preferences`` where the tool would not save them."""
    if url_path == OVERVIEW and not writes_config:
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            "overview_preferences applies to url_path='home', "
            "without config, patch or python_transform",
            suggestions=["Change the dashboard's config in a separate call"],
            context={"action": "set", "url_path": url_path},
        )
    )


async def refuse_unshown_default_write(
    client: Any, dashboards: list[dict[str, Any]]
) -> None:
    """Refuse a config for the old default slot where the Overview is built in.

    Home Assistant offers nothing here: its ``lovelace/config/save`` accepts
    the write, and nothing shows it until the next restart turns it into a
    dashboard of its own (``_async_migrate_default_config``). A ``lovelace``
    dashboard Core lists is an ordinary one and is written.
    """
    if any(d.get("url_path") == "lovelace" for d in dashboards):
        return
    if not await _is_builtin_overview(client):
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            "Home Assistant's default dashboard is its built-in Overview "
            "('home'), which has no config to replace. A config saved for "
            "'default'/'lovelace' is not shown until the next restart, when Home "
            "Assistant turns it into a separate dashboard, and into the default "
            "one if none is set.",
            suggestions=[_OWN_DASHBOARD_HINT, _PREFERENCES_HINT],
            context={"action": "set", "url_path": "lovelace"},
        )
    )
