"""``ha_manage_updates``: Home Assistant's update entities as the Updates page
and the update dialog act on them, Supervisor's release channel, and Repairs
issues (ignore, un-ignore, fix)."""

import asyncio
import logging
from typing import Annotated, Any, NoReturn

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..client.exceptions import (
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
    HomeAssistantError,
)
from ..errors import ErrorCode, create_error_response
from .coercion import JSON_STRING_COERCION
from .component_advice import raise_component_unusable
from .component_api import get_component_caps
from .core_refusals import core_refusal_fields, raise_core_refusal, refusal_code
from .core_release_analysis import core_release_analysis
from .frontend_text import entity_unavailable_error
from .helpers import (
    exception_to_structured_error,
    extract_structured_error_reason,
    extract_tool_error_message,
    get_entity_state_or_none,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
    tool_error_ha_code,
)
from .no_component import no_component_only
from .tool_hints import write_hints
from .update_channel import set_supervisor_channel, supervisor_channel
from .update_entities import (
    mark_server_app,
    read_dialog_installs,
    read_update_rows,
    read_updates_page,
    supervisor_kind,
)
from .update_page import (
    available_ids,
    button_ids,
    group_report,
    group_targets,
    page_listing,
)
from .update_release_notes import MAX_RELEASE_NOTES_LENGTH, release_notes_fields
from .update_repairs import fix_repair, set_repairs_ignored

logger = logging.getLogger(__name__)

_ACTIONS = (
    "list",
    "get",
    "refresh",
    "install",
    "skip",
    "clear_skipped",
    "set_channel",
    "ignore_repair",
    "unignore_repair",
    "fix_repair",
)


# Core's refusals of an update service, answered per item.
_CORE_REFUSALS = frozenset({"home_assistant_error", "service_validation_error"})
# How long ``refresh`` waits on an installation without the component, where
# the frontend's own wait cannot be read.
_SUPERVISOR_CHECK_WAIT = 15


@no_component_only
def _pending(row: dict[str, Any]) -> bool:
    """An offered update that was not skipped."""
    return row["update_available"] and row.get("skipped_version") is None


@no_component_only
def _pending_listing(
    rows: list[dict[str, Any]], include_skipped: bool
) -> tuple[dict[str, Any], set[str]]:
    """The ``list`` result on an installation without the component, where
    the Updates page is not read: the pending updates, and the skipped ones
    with ``include_skipped``; and the ids of the pending ones."""
    skipped = [row for row in rows if row.get("skipped_version") is not None]
    available = [row for row in rows if _pending(row)]
    result = {
        "success": True,
        "updates_available": len(available),
        "skipped_count": len(skipped),
        "updates": [*available, *(skipped if include_skipped else [])],
        "include_skipped": include_skipped,
    }
    return result, {row["entity_id"] for row in available}


@no_component_only
def _checked_without_component(rows: list[dict[str, Any]]) -> list[str]:
    """The entities a check asks where the page's own check is not read."""
    return [row["entity_id"] for row in rows if not row.get("restored")]


@no_component_only
async def _wait_for_supervisor_check(rows: list[dict[str, Any]]) -> None:
    """Wait for Supervisor's update entities, which check only after their
    coordinator's debounce."""
    if any(supervisor_kind(row) for row in rows):
        await asyncio.sleep(_SUPERVISOR_CHECK_WAIT)


def _server_restart_warning(row: dict[str, Any]) -> str:
    return (
        f"Installing {row['entity_id']} restarts this MCP server, which runs in "
        "that app, so the install call ends without an answer. Reconnect, then "
        "read the update again with action='get'."
    )


def _dialog_sends(dialog: dict[str, Any], backup: bool | None) -> dict[str, Any]:
    """What the frontend's update dialog sends for an install. A dialog whose
    install button is disabled cannot send the install, so its version is
    left out and Core answers. One that shows no button has no backup toggle
    to set either: the backup the caller asked for is sent as asked."""
    data = dict(dialog["sends"])
    if dialog["button_disabled"]:
        data.pop("version", None)
        if backup:
            data.setdefault("backup", True)
    return data


@no_component_only
def _sends_without_component(backup: bool | None) -> dict[str, Any]:
    """No dialog is read there: a backup is asked for only when the caller
    asks."""
    return {"backup": True} if backup else {}


def _install_request(
    row: dict[str, Any], sends: dict[str, Any], version: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The result item and the service data of the install of ``row``:
    ``sends``, with the caller's ``version`` as given."""
    data = dict(sends)
    if version is not None:
        data["version"] = version
    item = {"entity_id": row["entity_id"], "backup": data.get("backup", False)}
    if "version" in data:
        item["version"] = data["version"]
    return item, data


def _resolve_targets(
    rows: list[dict[str, Any]], ids: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The rows of ``ids``, and the not-found item of each id without one."""
    by_id = {row["entity_id"]: row for row in rows}
    # Core's service call no-ops silently on an entity it does not have,
    # which would read as success.
    missing = [
        create_error_response(
            ErrorCode.ENTITY_NOT_FOUND,
            f"Update entity not found: {eid}",
            context={"entity_id": eid},
            suggestions=["Use ha_manage_updates() to list update entities"],
        )
        for eid in ids
        if eid not in by_id
    ]
    return [by_id[eid] for eid in ids if eid in by_id], missing


def _unanswered_install(
    item: dict[str, Any], error: HomeAssistantConnectionError
) -> dict[str, Any]:
    """The item of an install Home Assistant was sent and did not answer: not
    a failure. After a timeout it runs on; after a dropped connection (a Core
    or OS update restarts Home Assistant) its outcome is unknown."""
    if error.timed_out:
        message = (
            "Home Assistant was sent this install and had not finished it "
            "within the request timeout; the install keeps running, and a Core "
            "or OS update restarts Home Assistant. Read the update again with "
            "action='get'; do not send the install again."
        )
    else:
        message = (
            "Home Assistant was sent this install and the connection dropped "
            "before it answered, so its outcome is unknown. Read the update "
            "with action='get': it is running if in_progress is true, done if "
            "installed_version changed, and otherwise it did not run and can "
            "be sent again."
        )
    return {"success": True, "partial": True, **item, "message": message}


def _unconfirmed_installs(
    results: list[dict[str, Any]], targets: list[dict[str, Any]]
) -> list[str]:
    """The installed updates whose readback does not show the asked version."""
    offered = {row["entity_id"]: row.get("latest_version") for row in targets}
    return [
        item["entity_id"]
        for item in results
        if item["success"]
        and (
            "installed_version" not in item
            or item["installed_version"]
            != item.get("version", offered.get(item["entity_id"]))
        )
    ]


class UpdateTools:
    """Update management tools for Home Assistant."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def _mark_server_app(
        self,
        rows: list[dict[str, Any]],
        warnings: list[str],
        available: set[str],
    ) -> None:
        """Mark the row of the app this server runs in; warn when its update
        is listed as available (``available``)."""
        own = await mark_server_app(self._client, rows)
        if own is not None and own["entity_id"] in available:
            warnings.append(_server_restart_warning(own))

    async def _send_restarting_last(
        self, targets: list[dict[str, Any]], warnings: list[str]
    ) -> None:
        """Move Core, whose update restarts Home Assistant, and then the app
        this server runs in to the end of an install, so a restart cuts off
        no other install; warn about the app's."""
        targets.sort(key=lambda row: supervisor_kind(row) == "core")
        own = await mark_server_app(self._client, targets)
        if own is not None:
            targets.remove(own)
            targets.append(own)
            warnings.append(_server_restart_warning(own))

    async def _list_updates(self, include_skipped: bool) -> dict[str, Any]:
        """The updates as the Updates page lists and groups them."""
        rows, warnings, page = await read_updates_page(self._client)
        if page is None:
            result, available = _pending_listing(rows, include_skipped)
        else:
            result = page_listing(rows, page, include_skipped)
            available = available_ids(page)
            # What Core refused the page, which lists the updates without it.
            warnings += page.get("refused") or []
        await self._mark_server_app(rows, warnings, available)
        if any(supervisor_kind(row) for row in rows):
            try:
                result["channel"] = await supervisor_channel(self._client)
            except ToolError as e:
                reason = extract_structured_error_reason(e) or str(e)
                warnings.append(
                    f"Supervisor's release channel could not be read ({reason}), "
                    "so channel is left out."
                )
        if warnings:
            result["warnings"] = warnings

        # Surface the MCP server's OWN update status alongside HA's updates so the
        # model is more likely to mention "you're on X, but Y is out" — this tool
        # is HA-centric, but spreading the ha-mcp self-update signal across the
        # status surfaces raises the odds an AI relays it. ``get_update_field`` is
        # best-effort and never raises; see ha_mcp.update_check for details.
        from ..update_check import get_update_field

        mcp_update = await get_update_field()
        if mcp_update is not None:
            result["ha_mcp_update"] = mcp_update

        return result

    async def _get_update_details(
        self,
        entity_id: str,
        include_release_notes: bool = False,
        language: str | None = None,
        release_notes_offset: int = 0,
    ) -> dict[str, Any]:
        """Internal helper to get details for a specific update entity."""
        if not entity_id.startswith("update."):
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "Invalid entity_id format. Must start with 'update.'",
                    context={"entity_id": entity_id},
                )
            )

        [row], warnings = await read_update_rows(self._client, entity_id)
        # Core's own state says whether the update is offered.
        offered = {entity_id} if row["update_available"] else set()
        await self._mark_server_app([row], warnings, offered)
        result: dict[str, Any] = {"success": True, **row}
        if warnings:
            result["warnings"] = warnings

        # The row carries every attribute Core wrote, under Core's own keys.
        is_core = supervisor_kind(row) == "core"
        notes = await release_notes_fields(
            self._client,
            entity_id,
            row,
            is_core=is_core,
            language=language,
            offset=release_notes_offset,
        )
        if notes_warnings := notes.pop("warnings", None):
            result["warnings"] = [*result.get("warnings", []), *notes_warnings]
        result.update(notes)
        installed = row.get("installed_version")
        target = row.get("latest_version")
        if include_release_notes and is_core and installed and target:
            analysis = await core_release_analysis(self._client, installed, target)
            warnings = [*result.get("warnings", []), *analysis.pop("warnings")]
            result.update(analysis)
            if warnings:
                result["warnings"] = warnings

        return result

    def _validate_batch(
        self,
        action: str,
        entity_ids: list[str] | str | None,
        groups: list[str] | str | None,
    ) -> tuple[list[str], list[str]]:
        """Validate the batch parameters; returns the (entity_ids, groups).
        Core refuses a call that names no update, and a version it cannot use."""
        ids = [entity_ids] if isinstance(entity_ids, str) else list(entity_ids or [])
        keys = [groups] if isinstance(groups, str) else list(groups or [])

        if keys and (ids or action != "install"):
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "groups is install-only and is not combined with entity_ids.",
                )
            )

        invalid = [e for e in ids if not e.startswith("update.")]
        if invalid:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "entity_ids must be 'update.' entities.",
                    context={"invalid_entity_ids": invalid},
                )
            )

        return list(dict.fromkeys(ids)), list(dict.fromkeys(keys))

    async def _handle_get_action(
        self,
        entity_ids: list[str] | str | None,
        include_release_notes: bool,
        language: str | None = None,
        release_notes_offset: int = 0,
    ) -> dict[str, Any]:
        """Validate the 'get' action's single-entity requirement and fetch details."""
        ids = [entity_ids] if isinstance(entity_ids, str) else list(entity_ids or [])
        if len(ids) != 1:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "'get' requires exactly one entity in entity_ids.",
                    context={"entity_ids": ids},
                )
            )
        return await self._get_update_details(
            ids[0], bool(include_release_notes), language, release_notes_offset
        )

    async def _group_install(
        self, keys: list[str]
    ) -> tuple[list[dict[str, Any]], set[str], dict[str, list[str]]]:
        """The updates of the Updates page's groups ``keys`` to install, the
        ones among them a button installs, and what the install reports about
        those groups (``group_report``)."""
        rows, _, page = await read_updates_page(self._client)
        if page is None:
            raise_component_unusable(
                await get_component_caps(self._client),
                "the Updates page's groups cannot be read; install by entity_ids",
            )
        return (
            group_targets(rows, page, keys),
            button_ids(page, keys),
            group_report(page, keys),
        )

    async def _install_sends(
        self, targets: list[dict[str, Any]], by_button: set[str], backup: bool | None
    ) -> dict[str, dict[str, Any]]:
        """What the install of each target sends; a target that is gone by now
        has no entry. A group's button sends no data; every other install
        sends what its dialog sends, and so does a group's once the caller
        sets the dialog's backup toggle."""
        ids = [row["entity_id"] for row in targets]
        sends: dict[str, dict[str, Any]] = {
            entity_id: {}
            for entity_id in ids
            if entity_id in by_button and backup is None
        }
        ids = [entity_id for entity_id in ids if entity_id not in sends]
        dialogs = await read_dialog_installs(self._client, ids, backup)
        for entity_id in ids:
            if dialogs is None:
                sends[entity_id] = _sends_without_component(backup)
            elif entity_id in dialogs:
                sends[entity_id] = _dialog_sends(dialogs[entity_id], backup)
        return sends

    async def _send_update_call(
        self, action: str, target: dict[str, Any], data: dict[str, Any]
    ) -> dict[str, Any]:
        """Core's answer to the call."""
        answer: dict[str, Any] = await self._client.run_ws_command(
            {
                "type": "call_service",
                "domain": "update",
                "service": action,
                "target": target,
                "service_data": data,
                # Core answers an install once it has finished, so it gets
                # the client's request timeout rather than a fast command's.
                "_wait_timeout": self._client.timeout,
            },
            expected_error_codes=_CORE_REFUSALS,
        )
        return answer

    async def _row_now(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """``row`` with its entity's state read again, None when it is gone: an
        install runs for minutes, and one of them can take a later update's
        entity away. A read that fails leaves the row as it was, so the
        results before it are kept and the call itself meets the fault."""
        try:
            state = await get_entity_state_or_none(self._client, row["entity_id"])
        except HomeAssistantError as e:
            logger.debug("%s could not be read again: %s", row["entity_id"], e)
            return row
        if state is None:
            return None
        restored = state["attributes"].get("restored")
        return {**row, "state": state["state"], "restored": restored}

    async def _call_update_service(
        self,
        action: str,
        targets: list[dict[str, Any]],
        version: str | None,
        sends: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """One ``update.<action>`` over WebSocket per target; Core's refusal is
        that item's error, and a target that is gone or unavailable is refused
        unsent. A lost connection ends the batch: an install that was sent and
        got no answer is a partial item, any other call a failed one, and with
        no result before it the failure propagates. ``sends`` holds, by
        entity, what an install sends."""
        results: list[dict[str, Any]] = []
        for row in targets:
            item: dict[str, Any] = {"entity_id": row["entity_id"]}
            now = await self._row_now(row)
            if now is None or (action == "install" and row["entity_id"] not in sends):
                results.extend(_resolve_targets([], [row["entity_id"]])[1])
                continue
            if now["state"] == "unavailable":
                unread: list[str] = []
                skipped = await entity_unavailable_error(
                    self._client,
                    row["entity_id"],
                    now["state"],
                    "Its integration may not be loaded: check it under Settings > "
                    "Devices & services"
                    if now.get("restored")
                    else "Check its device and its integration under "
                    "Settings > Devices & services",
                    unread=unread,
                )
                results.append({**skipped, "warnings": unread} if unread else skipped)
                continue
            # Core refuses a version on the actions that take none.
            data: dict[str, Any] = {} if version is None else {"version": version}
            if action == "install":
                item, data = _install_request(row, sends[row["entity_id"]], version)
            try:
                answer = await self._send_update_call(
                    action, {"entity_id": row["entity_id"]}, data
                )
            except HomeAssistantCommandError as refusal:
                results.append(
                    create_error_response(
                        refusal_code(refusal),
                        str(refusal),
                        context={**item, **core_refusal_fields(refusal)},
                    )
                )
                continue
            except HomeAssistantConnectionError as e:
                if action == "install" and not isinstance(
                    e, HomeAssistantCommandNotSent
                ):
                    results.append(_unanswered_install(item, e))
                elif results:
                    results.append(
                        exception_to_structured_error(e, item, raise_error=False)
                    )
                else:
                    raise
                break
            results.append({"success": True, **item, **answer})
        return results

    async def _execute_batch_action(
        self,
        action: str,
        entity_ids: list[str] | str | None,
        groups: list[str] | str | None,
        backup: bool | None,
        version: str | None,
    ) -> dict[str, Any]:
        """Resolve targets, apply the update service, and build the batch response."""
        ids, keys = self._validate_batch(action, entity_ids, groups)
        if not ids and not keys:
            try:
                await self._send_update_call(action, {}, {})
            except HomeAssistantCommandError as refusal:
                named = "entity_ids or groups" if action == "install" else "entity_ids"
                hint = [f"HA-MCP hint: pass {named}."]
                unnamed = refusal.code == "invalid_format"
                raise_core_refusal(
                    f"update.{action}", refusal, suggestions=hint if unnamed else None
                )
        warnings: list[str] = []
        results: list[dict[str, Any]] = []
        by_button: set[str] = set()
        groups_report: dict[str, list[str]] = {}
        if keys:
            targets, by_button, groups_report = await self._group_install(keys)
        else:
            rows, warnings = await read_update_rows(self._client)
            targets, results = _resolve_targets(rows, ids)
        requested = len(targets) + len(results)

        sends: dict[str, dict[str, Any]] = {}
        if action == "install":
            await self._send_restarting_last(targets, warnings)
            sends = await self._install_sends(targets, by_button, backup)
        call_results = await self._call_update_service(action, targets, version, sends)
        results.extend(call_results)
        if any(r["success"] for r in call_results):
            warnings.extend(await self._read_back(action, call_results))

        failed = sum(1 for r in results if not r["success"])
        response: dict[str, Any] = {
            # Aggregate convention (matches ha_bulk-style tools): True only
            # when nothing failed — zero requested counts as success.
            "success": failed == 0,
            "action": action,
            "requested": requested,
            "succeeded": sum(1 for r in results if r["success"] and "partial" not in r),
            "failed": failed,
            "results": results,
        }
        not_started = [row["entity_id"] for row in targets[len(call_results) :]]
        if not_started or any("partial" in r for r in call_results):
            response["partial"] = True
            response["not_started"] = not_started
        response.update(groups_report)
        if not requested:
            response["note"] = "No matching pending updates to act on."
        elif action == "install" and (
            unconfirmed := _unconfirmed_installs(call_results, targets)
        ):
            response["note"] = (
                "Check with ha_manage_updates(action='get') that "
                "installed_version reached the version asked for: "
                f"{', '.join(unconfirmed)}."
            )
        if warnings:
            response["warnings"] = warnings
        return response

    async def _read_back(self, action: str, results: list[dict[str, Any]]) -> list[str]:
        """Add the fresh row to each successful item; the warning when the rows
        could not be read again."""
        try:
            rows, _ = await read_update_rows(self._client)
        except (HomeAssistantError, ToolError) as e:
            # The write is saved: a component failing here is a warning, like a
            # lost reply, so the caller does not repeat the write.
            if isinstance(e, ToolError) and (code := tool_error_ha_code(e)):
                reason = f"{code}: {extract_tool_error_message(e)}"
            else:
                reason = extract_structured_error_reason(e) or str(e)
            return [
                (
                    f"The updates could not be read back after {action} "
                    f"({reason}); each result is what Home Assistant "
                    "answered to the call."
                )
            ]
        fresh = {row["entity_id"]: row for row in rows}
        for item in results:
            if item["success"] and (row := fresh.get(item["entity_id"])):
                item.update({**row, **item})
        return []

    async def _refresh_updates(self, include_skipped: bool) -> dict[str, Any]:
        """Ask the update entities to check now and wait, as the Updates
        page's "Check for updates" does, then list them."""
        rows, _, page = await read_updates_page(self._client)
        entity_ids = (
            _checked_without_component(rows)
            if page is None
            else list(page["check_asks"])
        )
        answer: dict[str, Any] = {}
        if entity_ids:
            try:
                answer = await self._client.run_ws_command(
                    {
                        "type": "call_service",
                        "domain": "homeassistant",
                        "service": "update_entity",
                        "target": {"entity_id": entity_ids},
                        # Core answers once each entity has run its update; an
                        # entity whose coordinator debounces it checks later.
                        "_wait_timeout": self._client.timeout,
                    },
                    expected_error_codes=_CORE_REFUSALS,
                )
            except HomeAssistantCommandError as refusal:
                raise_core_refusal("Home Assistant did not check for updates", refusal)
            if page is None:
                await _wait_for_supervisor_check(rows)
            else:
                await asyncio.sleep(page["check_wait"])
        result = {**await self._list_updates(include_skipped), **answer}
        result["refreshed"] = len(entity_ids)
        if not entity_ids:
            if page is None:
                result["note"] = "Home Assistant has no update entities to check."
            else:
                # What the page's check shows in place of checking.
                result["alert"] = page["check_alert"]
        return result

    async def _set_channel(self, channel: str | None) -> dict[str, Any]:
        """Set Supervisor's release channel and return the one it reports."""
        return await set_supervisor_channel(self._client, channel)

    def _handle_update_error(self, e: Exception) -> NoReturn:
        """Map a failure to a structured tool error; always raises."""
        logger.error(f"Failed to manage updates: {e}")
        exception_to_structured_error(
            e,
            suggestions=[
                "Check Home Assistant connection",
                "Use ha_manage_updates() to inspect available updates",
            ],
        )

    @tool(
        name="ha_manage_updates",
        tags={"System"},
        annotations=write_hints(
            "Manage Updates", destructive=True, idempotent=False, open_world=True
        ),
    )
    @log_tool_usage
    async def ha_manage_updates(
        self,
        action: Annotated[
            str,
            Field(
                description="'list' (all pending updates, default), 'get' "
                "(details/release notes for one update), 'refresh' (have every "
                "integration check for updates now, then list), 'install' (apply "
                "pending updates), 'skip' (hide the offered version), "
                "'clear_skipped' (re-offer a skipped version), 'set_channel' "
                "(Supervisor's release channel), 'ignore_repair' (dismiss "
                "Repairs issues, as the Repairs UI's Ignore does), "
                "'unignore_repair' (show them again), or 'fix_repair' (run a "
                "Repairs issue's fix flow, one step per call; a statistics "
                "repair has none: fix what its data reports with "
                "ha_manage_logs).",
                default="list",
            ),
        ] = "list",
        entity_ids: Annotated[
            list[str] | str | None,
            JSON_STRING_COERCION,
            Field(
                description="Update entity_id(s) to act on. 'get' takes exactly "
                "one; skip/clear_skipped require at least one; for install, "
                "mutually exclusive with groups.",
                default=None,
            ),
        ] = None,
        groups: Annotated[
            list[str] | str | None,
            JSON_STRING_COERCION,
            Field(
                description="For install: the key of each Updates page group "
                "to update, taken from 'list' (groups[].key). Installs the "
                "group's updates that are not installing already, as the "
                "page's update button does; a key the page has no group for "
                "comes back in groups_not_on_page. Needs the HA-MCP component.",
                default=None,
            ),
        ] = None,
        include_skipped: Annotated[
            bool,
            Field(
                description="For list: include updates that have been skipped.",
                default=False,
            ),
        ] = False,
        include_release_notes: Annotated[
            bool,
            Field(
                description="For get on the Core update: read the breaking changes of "
                "every stable release after installed_version up to latest_version "
                "(monthly release posts and patch releases). Adds breaking_changes "
                "(entries with their integration domains and whether one is "
                "installed; versions_checked; versions_unverified, the releases "
                "that could not be read, for which no entries does not mean none; "
                "repairs, the Repairs issues Home Assistant gives a breaking "
                "version), multi_version_release_notes and installed_integrations.",
                default=False,
            ),
        ] = False,
        backup: Annotated[
            bool | None,
            Field(
                description="For install: the update dialog's backup toggle. "
                "Omitted, an update named in entity_ids gets the toggle as the "
                "dialog loads it (Home Assistant's backup-before-update "
                "settings), and so does a group without an update button; one "
                "with a button gets what the button sends, no backup. "
                "Each result item says whether a backup was asked for. Without "
                "the component it is sent only when given, and Home Assistant "
                "refuses it where unsupported.",
                default=None,
            ),
        ] = None,
        version: Annotated[
            str | None,
            Field(
                description="For install: the version to install instead of "
                "latest_version, asked of every update the call installs. Home "
                "Assistant refuses it for an update without the "
                "'specific_version' feature. Omitted, the "
                "install asks for what the update dialog asks for.",
                default=None,
            ),
        ] = None,
        channel: Annotated[
            str | None,
            Field(
                description="For set_channel: the release channel Supervisor "
                "follows, such as 'stable' or 'beta'; Supervisor validates it. "
                "'list' returns the current one as channel where a Supervisor "
                "answers.",
                default=None,
            ),
        ] = None,
        repairs: Annotated[
            list[dict[str, Any]] | None,
            JSON_STRING_COERCION,
            Field(
                description="The Repairs issues to act on, as [{'domain': ..., "
                "'issue_id': ...}] taken from ha_get_overview's repairs. "
                "fix_repair takes exactly one.",
                default=None,
            ),
        ] = None,
        flow_id: Annotated[
            str | None,
            Field(
                description="For fix_repair: continue an open fix flow, the "
                "flow_id a previous call returned, with the same repairs item. "
                "With config or menu_choice it answers the step; alone it "
                "returns the step again.",
                default=None,
            ),
        ] = None,
        config: Annotated[
            dict[str, Any] | list[dict[str, Any]] | None,
            JSON_STRING_COERCION,
            Field(
                description="For fix_repair: the values for the form the flow is "
                "at ({} confirms a form without fields); a list answers that "
                "form and the ones after it, one object per form in order. "
                "Without flow_id it answers the new flow's first form. Home "
                "Assistant validates each answer.",
                default=None,
            ),
        ] = None,
        menu_choice: Annotated[
            str | None,
            Field(
                description="For fix_repair: the option to pick at a menu step. "
                "Refused when the step is not a menu or does not offer it.",
                default=None,
            ),
        ] = None,
        abort: Annotated[
            bool,
            Field(
                description="For fix_repair with flow_id: end the open fix flow "
                "without fixing; the issue stays.",
                default=False,
            ),
        ] = False,
        language: Annotated[
            str | None,
            Field(
                description="For get: the language of the messages Home Assistant "
                "adds to the release notes, such as 'de' (default: its "
                "configured language).",
                default=None,
            ),
        ] = None,
        release_notes_offset: Annotated[
            int,
            Field(
                description="For get: the character of release_notes to start "
                f"from. Notes longer than {MAX_RELEASE_NOTES_LENGTH} characters "
                "come in pages; release_notes_next_offset gives the next page's "
                "offset, in the source release_notes_source names.",
                default=0,
                ge=0,
            ),
        ] = 0,
    ) -> dict[str, Any]:
        """Manage Home Assistant updates (list, get, refresh, install, skip, clear_skipped, set_channel) and Repairs issues (ignore, unignore, fix).

        Covers Core, OS, Supervisor, apps (add-ons), device firmware and
        Marketplace update entities, plus the issues under Settings > System >
        Repairs. Do not use it to find Repairs issues (ha_get_overview lists
        them) or to manage an app beyond its update (ha_manage_app).

        'list' returns what the Updates page shows, read from the installed
        frontend: groups (the page's groups of installable updates, each with
        its key, title, entity_ids and whether it has an update button),
        not_installable, and with include_skipped the skipped ones; the order
        within a list is not the page's display order. An update
        row is Home Assistant's state with all its attributes
        (update_percentage shows an install's progress) plus platform,
        features (Home Assistant's feature names) and hassio_kind (which of
        Supervisor's updates it is). Without the ha_mcp_tools component there
        are no groups, features is None and warnings says so; Home Assistant
        then refuses what an update does not support. In Read Only Mode only
        'list' and 'get' run.

        Nothing reports when the update entities are done checking, so
        'refresh' reads the list after the wait the Updates page takes; when
        the page would check nothing, alert carries the message it shows.

        'install' blocks until each update finishes, which takes minutes, and
        a Core or OS update restarts Home Assistant. An install that comes
        back without Home Assistant's answer is a partial item whose message
        says whether it keeps running or must be read again before a resend,
        and not_started lists the batch targets that were not sent. An update
        that is unavailable (its device is offline, or its integration is not
        loaded: restored true) is listed but not written to. When this server runs as an app, its own
        app's update (runs_this_server true) is sent last: installing it
        restarts this server, so that call ends without an answer; reconnect
        and read it with action='get'. Finished updates drop out of 'list',
        which also returns ha_mcp_update, this MCP server's own update status.

        A fix flow runs as the Repairs dialog runs it: each call returns Home
        Assistant's step as step, with flow_id while the flow is open, until
        the result says the issue is fixed or the flow aborted. A progress
        step is returned, not waited on.

        EXAMPLES:
        - Pre-update analysis: ha_manage_updates(action="get", entity_ids=["update.home_assistant_core_update"], include_release_notes=True)
        - Update a group as its button does: ha_manage_updates(action="install", groups=["<key from list>"])
        - Dismiss a repair: ha_manage_updates(action="ignore_repair", repairs=[{"domain": "sun", "issue_id": "abc"}])
        - Fix a repair: ha_manage_updates(action="fix_repair", repairs=[{"domain": "sun", "issue_id": "abc"}]), then the same call with flow_id and config={}
        """
        try:
            if action == "list":
                return await self._list_updates(bool(include_skipped))

            if action == "get":
                return await self._handle_get_action(
                    entity_ids,
                    bool(include_release_notes),
                    language,
                    release_notes_offset,
                )

            if action == "refresh":
                return await self._refresh_updates(bool(include_skipped))

            if action == "set_channel":
                return await self._set_channel(channel)

            if action in ("ignore_repair", "unignore_repair"):
                return await set_repairs_ignored(self._client, action, repairs)

            if action == "fix_repair":
                return await fix_repair(
                    self._client,
                    repairs,
                    flow_id=flow_id,
                    config=config,
                    menu_choice=menu_choice,
                    abort=bool(abort),
                )

            if action not in ("install", "skip", "clear_skipped"):
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        f"Invalid action '{action}'. Must be one of: "
                        f"{', '.join(_ACTIONS)}.",
                        context={"action": action},
                    )
                )

            return await self._execute_batch_action(
                action, entity_ids, groups, backup, version
            )

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            self._handle_update_error(e)
            return (
                None  # exception_to_structured_error always raises; explicit for CodeQL
            )


def register_update_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register Home Assistant update management tools."""
    register_tool_methods(mcp, UpdateTools(client))
