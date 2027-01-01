"""Stored automations, scripts and scenes, edited at the version the caller read.

The component's ``config_editor`` command runs Core's own config editor, which
compares that version and writes under one lock, and waits for the reload a save
starts. ``config_hash`` is then Core's ``config_version``. Core's REST config
API, with this server's own hash, serves an installation without the component.

Core 2026.12 has no config editor and takes the REST route with the component
too. That case (``editor: False`` in the component's answer) is only for the
2027.1 beta: remove it once 2027.1 is released. The REST route itself stays, for
installations without the component.
"""

from __future__ import annotations

from typing import Annotated, Any, NamedTuple, NoReturn

from pydantic import Field

from ..client.exceptions import ConfigRejected
from ..client.rest_client import HomeAssistantAPIError, HomeAssistantError
from ..errors import ErrorCode, create_error_response
from ..utils.config_hash import compute_config_hash
from .component_advice import raise_component_unusable
from .component_api import ask_component, component_serves, write_through_component
from .core_refusals import failure_warning
from .helpers import raise_tool_error

_COMMAND = "config_editor"

DeleteHashParam = Annotated[
    str | None,
    Field(
        description=(
            "config_hash from the matching get tool: delete only the version you "
            "read. Omit it to delete whatever is stored. Needs the ha_mcp_tools "
            "component."
        ),
        default=None,
    ),
]


class StoredItem(NamedTuple):
    """An item as Core stores it, and the version a write of it names.
    ``core_compares``: Core's editor compares that version as it writes, so
    a plain save leaves the comparison to it."""

    config: dict[str, Any]
    version: str
    core_compares: bool = False


class SavedItem(NamedTuple):
    """What Core's editor stored. Without a ``reload_error`` the reload the save
    started has ended, so the item's entity is the one it describes.
    ``entity_id`` is None while Core has no entity for the item, ``version`` when
    the item was gone again after the save."""

    version: str | None
    reload_error: HomeAssistantError | None
    entity_id: str | None

    def warn_not_loaded(self, result: dict[str, Any]) -> None:
        """Pass on why Home Assistant still runs what it had loaded."""
        if self.reload_error is not None:
            what = "Saved, but Home Assistant has not loaded it"
            warning = failure_warning(what, self.reload_error)
            result.setdefault("warnings", []).append(warning)


async def _rest_item(client: Any, domain: str, key: str) -> StoredItem | None:
    try:
        config = await client._request("GET", client.config_path(domain, key))
    except HomeAssistantAPIError as e:
        if e.status_code == 404:
            return None
        raise
    return StoredItem(config, compute_config_hash(config))


async def read_stored(client: Any, domain: str, key: str) -> StoredItem | None:
    """The item stored under ``key``; None when there is none."""
    reply = await ask_component(client, _COMMAND, action="read", domain=domain, key=key)
    if reply is None or not reply["editor"]:
        return await _rest_item(client, domain, key)
    stored = reply["stored"]
    if stored is None:
        return None
    return StoredItem(stored["config"], stored["config_version"], core_compares=True)


def _raise_changed(domain: str, key: str, message: str, action: str) -> NoReturn:
    """The item is no longer at the version the caller read."""
    read = f"Read it again with ha_config_get_{domain}"
    then = (
        "delete it with that config_hash if it should still go"
        if action == "delete"
        else "apply your change to that config and pass its config_hash"
    )
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            message,
            suggestions=[f"{read}, then {then}"],
            context={f"{domain}_id": key},
        )
    )


async def _edit(
    client: Any, domain: str, key: str, version: str | None, **fields: Any
) -> dict[str, Any] | None:
    """The editor's answer to a write; None when no editor was there to ask.
    Core's refusal of a version that is no longer the stored one is raised."""
    if version is not None:
        fields["config_version"] = version
    context = {"action": fields["action"], f"{domain}_id": key}
    reply = await write_through_component(
        client, _COMMAND, context, domain=domain, key=key, **fields
    )
    if reply is None or not reply["editor"]:
        return None
    if "changed" in reply:
        _raise_changed(domain, key, reply["changed"], fields["action"])
    return reply


async def save_stored(
    client: Any, domain: str, key: str, config: dict[str, Any], version: str | None
) -> SavedItem | None:
    """Save ``config`` under ``key`` through Core's editor, over ``version`` alone
    when one is given. None when there is no editor: nothing was written."""
    reply = await _edit(client, domain, key, version, action="save", config=config)
    if reply is None:
        return None
    if "invalid_key" in reply:
        raise ConfigRejected(reply["invalid_key"], key_refused=True)
    if "invalid" in reply:
        raise ConfigRejected(reply["invalid"], reply["errors"])
    saved, problem = reply["saved"], reply["reload_error"]
    return SavedItem(
        saved["config_version"] if saved else None,
        HomeAssistantError(problem) if problem else None,
        reply["entity_id"],
    )


async def delete_stored(
    client: Any, domain: str, key: str, version: str | None
) -> dict[str, Any] | None:
    """Delete the item through Core's editor, only at ``version`` when one is
    given, and return its config; a 404 when nothing is stored under ``key``,
    with or without a version. None when there is no editor: nothing was
    deleted, and ``version`` is the caller's to compare. Without the component
    nothing can compare a ``version``, and the delete is refused."""
    reply = await _edit(client, domain, key, version, action="delete")
    if reply is not None:
        deleted: dict[str, Any] | None = reply["deleted"]
        if deleted is None:
            raise HomeAssistantAPIError(
                f"{domain.capitalize()} not found: {key}", status_code=404
            )
        return deleted
    if version is not None and not await component_serves(client):
        raise_component_unusable(None, "config_hash cannot be checked on a delete")
    return None
