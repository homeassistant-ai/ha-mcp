"""A config entry's own settings and a config subentry's title.

The entry's title and system options (the integration page's Rename and System
options) go to Core's ``config_entries/update`` as given: Core's schema decides
which keys it takes, and Core reloads a loaded entry whose polling changed. A
subentry is renamed with ``config_entries/subentries/update``. Neither runs a
flow.
"""

from __future__ import annotations

from typing import Any, NoReturn

from ..client.exceptions import NO_ANSWER_ERRORS
from ..client.rest_client import (
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .config_entry_flow import refuse_component_entry
from .config_flows_in_progress import ignore_flow, reject_ignore_conflicts
from .core_contract import command_payload
from .helpers import (
    APPLIED_BUT_UNVERIFIED,
    raise_core_refusal,
    raise_tool_error,
    validate_identifier_not_empty,
)


async def set_entry_settings_or_ignore(
    client: Any,
    *,
    entry_id: str | None,
    subentry_id: str | None,
    domain: str | None,
    flow_id: str | None,
    entry_settings: dict[str, Any] | None,
    ignore: str | None,
    others: dict[str, Any],
) -> dict[str, Any]:
    """``ha_set_integration``'s entry_settings and ignore modes."""
    if entry_settings is not None:
        _reject_conflicts(
            entry_id,
            {**others, "domain": domain, "flow_id": flow_id, "ignore": ignore},
        )
        if subentry_id is not None:
            return await update_subentry(
                client, str(entry_id), subentry_id, entry_settings
            )
        return await update_entry_settings(client, str(entry_id), entry_settings)
    reject_ignore_conflicts(
        domain,
        flow_id,
        {**others, "entry_id": entry_id, "subentry_id": subentry_id},
    )
    title = validate_identifier_not_empty(
        ignore,
        "ignore",
        suggestions=[
            (
                "Pass the title the ignored entry keeps, e.g. the discovery's "
                "context.title_placeholders name."
            )
        ],
    )
    return await ignore_flow(client, str(domain).strip().lower(), str(flow_id), title)


def _reject_conflicts(entry_id: str | None, others: dict[str, Any]) -> None:
    """entry_settings takes entry_id (and subentry_id for a subentry) only."""
    # An empty selector of another mode is still that mode asked for.
    selectors = ("domain", "flow_id", "ignore")
    given = sorted(
        name
        for name, value in others.items()
        if (value is not None if name in selectors else value)
    )
    if entry_id is None or given:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "entry_settings applies with entry_id (and subentry_id to rename "
                "a subentry) only" + (f"; drop {', '.join(given)}" if given else ""),
                suggestions=[
                    (
                        "Example: ha_set_integration(entry_id='abc123', "
                        "entry_settings={'title': 'Kitchen', 'pref_disable_polling': True})"
                    )
                ],
            )
        )


async def update_entry_settings(
    client: Any, entry_id: str, settings: dict[str, Any]
) -> dict[str, Any]:
    """Send ``settings`` to ``config_entries/update`` and return Core's entry."""
    entry_id = validate_identifier_not_empty(entry_id, "entry_id")
    message = {
        **command_payload("config_entries/update", settings),
        "entry_id": entry_id,
    }
    entry = await client.get_config_entry(entry_id)
    refuse_component_entry(entry.get("domain"), action="change", entry_id=entry_id)
    result = await send_settings_write(client, message, {"entry_id": entry_id})
    if not result.get("success"):
        raise_core_refusal(
            "Home Assistant refused the entry settings", result, {"entry_id": entry_id}
        )
    answer = result.get("result") or {}
    response: dict[str, Any] = {
        "success": True,
        "entry_id": entry_id,
        "entry": answer.get("config_entry"),
        "require_restart": answer.get("require_restart"),
    }
    if answer.get("require_restart"):
        response["warnings"] = [
            (
                "Home Assistant could not reload the entry with its new settings; "
                "restart Home Assistant to apply them."
            )
        ]
    return response


async def rename_config_subentry(
    client: Any,
    entry_id: str | None,
    subentry_id: str | None,
    name: str,
    *,
    others: dict[str, Any],
) -> dict[str, Any]:
    """``ha_config_set_helper(helper_type="config_subentry", name=...)``."""
    given = sorted(key for key, value in others.items() if value)
    if entry_id is None or subentry_id is None or given:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "name renames an existing config subentry: pass entry_id and "
                "subentry_id with it and no flow arguments"
                + (f"; drop {', '.join(given)}" if given else ""),
                suggestions=[
                    (
                        "Example: ha_config_set_helper(helper_type="
                        "'config_subentry', entry_id='abc123', "
                        "subentry_id='sub123', name='Kitchen agent')"
                    ),
                    (
                        "To create a subentry, leave name out and answer its "
                        "form with config."
                    ),
                ],
            )
        )
    response = await update_subentry(client, entry_id, subentry_id, {"title": name})
    return {**response, "helper_type": "config_subentry", "operation": "renamed"}


async def update_subentry(
    client: Any, entry_id: str, subentry_id: str, settings: dict[str, Any]
) -> dict[str, Any]:
    """Send ``settings`` (its ``title``) to ``config_entries/subentries/update``
    and return the subentry's row as Core lists it after."""
    entry_id = validate_identifier_not_empty(entry_id, "entry_id")
    subentry_id = validate_identifier_not_empty(subentry_id, "subentry_id")
    context = {"entry_id": entry_id, "subentry_id": subentry_id}
    message = {
        **command_payload("config_entries/subentries/update", settings),
        **context,
    }
    entry = await client.get_config_entry(entry_id)
    refuse_component_entry(entry.get("domain"), action="change", entry_id=entry_id)
    result = await send_settings_write(client, message, context)
    if not result.get("success"):
        raise_core_refusal(
            "Home Assistant refused the subentry settings", result, context
        )
    try:
        listed = await client.list_config_subentries(entry_id)
    except HomeAssistantConnectionError as exc:
        listed = {"success": False, "error": str(exc)}
    rows = listed.get("result") if listed.get("success") else None
    subentry = next(
        (row for row in rows or [] if row.get("subentry_id") == subentry_id), None
    )
    response: dict[str, Any] = {"success": True, **context, "subentry": subentry}
    if subentry is None:
        response["warnings"] = [
            (
                "The subentry was updated, but reading it back failed: "
                f"{listed.get('error')}"
            )
        ]
    return response


async def send_settings_write(
    client: Any, message: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Send a settings write; a lost answer is reported as possibly applied."""
    try:
        result: dict[str, Any] = await client.send_websocket_message(message)
    except HomeAssistantCommandNotSent:
        raise
    except (TimeoutError, *NO_ANSWER_ERRORS) as exc:
        _raise_no_answer(exc, message["type"], context)
    return result


def _raise_no_answer(
    cause: BaseException, command: str, context: dict[str, Any]
) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.TIMEOUT_OPERATION
            if isinstance(cause, TimeoutError | HomeAssistantCommandTimeout)
            else ErrorCode.SERVICE_CALL_FAILED,
            f"Home Assistant did not answer {command} ({type(cause).__name__}); "
            "the change may have been applied",
            suggestions=[
                "Read the subentry back with ha_get_integration(entry_id=..., "
                "include_subentries=True) before retrying."
                if "subentry_id" in context
                else "Read the entry back with ha_get_integration(entry_id=...) "
                "before retrying."
            ],
            context={**context, "status": APPLIED_BUT_UNVERIFIED},
        )
    )
