"""The update entities ``ha_manage_updates`` reads, one flat row per entity.

The component's ``update_entities`` bridge names each entity's features from
Core's ``UpdateEntityFeature`` and, when asked, returns the Updates page of
those states as the installed frontend lists and groups them; its
``update_installs`` returns what the frontend's update dialog sends to
install one. Without the component the rows come from Core's states and entity
registry, with ``supported_features`` left undecoded and no page.
"""

import logging
from typing import Any, NoReturn

from .._vendor.fastmcp.exceptions import ToolError
from .._version import is_running_in_addon
from ..client.exceptions import HomeAssistantConnectionError
from ..errors import ErrorCode, create_error_response
from .component_advice import install_hint_if_absent
from .component_api import ask_component, component_failed
from .helpers import get_entity_state_or_none, raise_tool_error
from .no_component import no_component_only
from .update_categories import categorize_update

logger = logging.getLogger(__name__)

_COMMAND = "update_entities"
_INSTALLS = "update_installs"
_NO_FEATURES_WARNING = (
    "Each row carries Home Assistant's supported_features number; decoding it "
    "into feature names (which updates can be installed, backed up or "
    "installed at a chosen version) needs the HA-MCP component, so features "
    "and can_install are None."
)
_NO_CATEGORIES_WARNING = (
    "Home Assistant's entity registry could not be read, so the integration "
    "behind each update and its category could not be determined."
)


def _raise_not_found(entity_id: str) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.ENTITY_NOT_FOUND,
            f"Update entity not found: {entity_id}",
            context={"entity_id": entity_id},
            suggestions=[
                (
                    "Use ha_manage_updates() without entity_ids to see all "
                    "available updates"
                )
            ],
        )
    )


def _row(
    state: dict[str, Any],
    platform: str | None,
    features: list[str] | None,
    **own: Any,
) -> dict[str, Any]:
    attributes: dict[str, Any] = state.get("attributes") or {}
    return {
        **attributes,
        "entity_id": state["entity_id"],
        "state": state["state"],
        "update_available": state["state"] == "on",
        "platform": platform,
        "features": features,
        **own,
    }


def supervisor_kind(row: dict[str, Any]) -> str | None:
    """Which of Supervisor's updates a row is (None for any other): with the
    component, as it read Core's hassio entity class."""
    kind: str | None = row.get("hassio_kind")
    return kind


def _bridge_row(row: Any) -> dict[str, Any] | None:
    if not (
        isinstance(row, dict)
        and isinstance(row.get("entity_id"), str)
        and isinstance(row.get("state"), str)
        and isinstance(row.get("attributes"), dict)
        and isinstance(row.get("features"), list)
        and isinstance(row.get("hassio_kind"), str | None)
    ):
        return None
    return _row(
        row, row.get("platform"), row["features"], hassio_kind=row.get("hassio_kind")
    )


def _page_lists(page: Any) -> bool:
    """Whether ``page`` is the Updates page as the bridge returns it."""
    return (
        isinstance(page, dict)
        and isinstance(page.get("groups"), list)
        and all(
            isinstance(group, dict)
            and isinstance(group.get("key"), str)
            and isinstance(group.get("entity_ids"), list)
            and isinstance(group.get("button_installs"), list)
            for group in page["groups"]
        )
        and isinstance(page.get("not_installable"), list)
        and isinstance(page.get("not_installable_with_skipped"), list)
        and isinstance(page.get("skipped"), list)
        and isinstance(page.get("check_asks"), list)
        and isinstance(page.get("check_wait"), int | float)
    )


async def _bridge_reply(
    client: Any, entity_id: str | None, page: bool = False
) -> tuple[list[dict[str, Any]], Any] | None:
    """The component's update rows and its page (None unless asked for), or
    None to leave the listing to the no-component route."""
    params: dict[str, Any] = {}
    if entity_id is not None:
        params["entity_id"] = entity_id
    if page:
        params["page"] = True
    reply = await ask_component(client, _COMMAND, **params)
    if reply is None:
        return None
    updates = reply.get("updates")
    if not isinstance(updates, list):
        component_failed(f"ha_mcp_tools/{_COMMAND}", "answered without an update list")
        return None
    rows = [_bridge_row(row) for row in updates]
    if None in rows:
        component_failed(f"ha_mcp_tools/{_COMMAND}", "answered with a malformed row")
        return None
    if entity_id is not None and not rows:
        _raise_not_found(entity_id)
    return [row for row in rows if row is not None], reply.get("page")


async def _update_platforms(client: Any) -> dict[str, str] | None:
    """Each registered update entity's integration; None when the registry
    could not be read."""
    try:
        reply = await client.send_websocket_message(
            {"type": "config/entity_registry/list_for_display"}
        )
    except HomeAssistantConnectionError as e:
        logger.debug("Entity registry unreachable for update categories: %s", e)
        return None
    if not reply.get("success"):
        return None
    return {
        row["ei"]: row["pl"]
        for row in (reply.get("result") or {}).get("entities", [])
        if row.get("ei", "").startswith("update.") and row.get("pl")
    }


@no_component_only
async def _core_rows(
    client: Any, entity_id: str | None
) -> tuple[list[dict[str, Any]], list[str]]:
    if entity_id is None:
        states = [
            s
            for s in await client.get_states()
            if s.get("entity_id", "").startswith("update.")
        ]
    else:
        state = await get_entity_state_or_none(client, entity_id)
        if state is None:
            _raise_not_found(entity_id)
        states = [state]
    warnings = [_NO_FEATURES_WARNING + install_hint_if_absent(client)]
    platforms = await _update_platforms(client)
    if platforms is None:
        warnings.append(_NO_CATEGORIES_WARNING)
    rows = []
    for s in states:
        platform = (platforms or {}).get(s["entity_id"])
        category, kind = (
            (None, None)
            if platforms is None
            else categorize_update(platform, s.get("attributes") or {})
        )
        rows.append(
            _row(
                s,
                platform,
                None,
                category=category,
                hassio_kind=kind,
                can_install=None,
            )
        )
    return rows, warnings


async def read_update_rows(
    client: Any, entity_id: str | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    """The update rows (every update entity, or ``entity_id`` alone) and the
    warnings that say what they could not tell.

    A row holds all of Core's attributes, then ``entity_id``, ``state``,
    ``update_available``, ``platform``, ``features`` (the lowercase
    ``UpdateEntityFeature`` names) and ``hassio_kind``, which of Supervisor's
    updates Core's entity class makes it. An installation without the
    component gets the rows of its own route (``_core_rows``). An
    ``entity_id`` that names no update entity raises ENTITY_NOT_FOUND.
    """
    reply = await _bridge_reply(client, entity_id)
    if reply is not None:
        return reply[0], []
    return await _core_rows(client, entity_id)


async def read_updates_page(
    client: Any,
) -> tuple[list[dict[str, Any]], list[str], dict[str, Any] | None]:
    """Every update row, the warnings, and the Updates page of those rows as
    the installed frontend lists and groups them, None without the component.

    The page holds ``groups`` (``key``, ``title``, ``show_update_button``,
    ``entity_ids`` and ``button_installs``, what the group's button
    installs), ``not_installable``, ``not_installable_with_skipped``,
    ``skipped``, ``check_asks`` (the entities its "Check for updates" asks),
    ``check_wait`` (the seconds it then waits) and ``check_alert`` (the
    title and text it shows when it asks none, else None).
    """
    reply = await _bridge_reply(client, None, page=True)
    if reply is None:
        rows, warnings = await _core_rows(client, None)
        return rows, warnings, None
    rows, page = reply
    if _page_lists(page):
        return rows, [], page
    component_failed(f"ha_mcp_tools/{_COMMAND}", "answered with a malformed page")
    rows, warnings = await _core_rows(client, None)
    return rows, warnings, None


async def read_dialog_installs(
    client: Any, entity_ids: list[str], backup: bool | None
) -> dict[str, dict[str, Any]] | None:
    """What the frontend's update dialog sends to install each of
    ``entity_ids`` (``sends``), with its backup toggle as it loads (``backup``
    None) or switched on or off, and whether its install button is disabled;
    an update that is gone by now has no entry. None without the component."""
    if not entity_ids:
        return {}
    reply = await ask_component(client, _INSTALLS, entity_ids=entity_ids, backup=backup)
    if reply is None:
        return None
    installs = reply.get("installs")
    if not isinstance(installs, dict) or not all(
        isinstance(item, dict)
        and isinstance(item.get("sends"), dict)
        and isinstance(item.get("button_disabled"), bool)
        for item in installs.values()
    ):
        component_failed(f"ha_mcp_tools/{_INSTALLS}", "answered without the installs")
        return None
    return installs


async def mark_server_app(
    client: Any, rows: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The row of the app this server runs in, marked ``runs_this_server``.

    The hassio platform titles an app's update with the app's name, which
    Supervisor's ``/addons/self/info`` returns. None outside the app, when no
    row is an app's, or when Supervisor could not be read.
    """
    apps = [row for row in rows if supervisor_kind(row) == "addons"]
    if not apps or not is_running_in_addon():
        return None
    from .app_supervisor_calls import _supervisor_api_call

    try:
        reply = await _supervisor_api_call(client, "/addons/self/info")
    except ToolError as e:
        logger.debug("This app's own info could not be read: %s", e)
        return None
    info = reply.get("result")
    name = info.get("name") if isinstance(info, dict) else None
    own = next((row for row in apps if name and row.get("title") == name), None)
    if own is not None:
        own["runs_this_server"] = True
    return own
