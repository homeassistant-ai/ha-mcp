"""The read behind :meth:`HomeAssistantClient.get_config_entry`.

Core's WebSocket ``config_entries/get_single`` answers ``{"config_entry":
fragment}`` or ``not_found``. It is admin-only and the entry list is not, so a
token whose user is not an admin reads the entry from that list.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .rest_client import HomeAssistantAPIError, HomeAssistantCommandError

if TYPE_CHECKING:
    from .rest.config_entries import ConfigEntriesMixin


async def read_config_entry(
    client: ConfigEntriesMixin, entry_id: str
) -> dict[str, Any]:
    found: dict[str, Any] | None = None
    try:
        result = await client.run_ws_command(
            {"type": "config_entries/get_single", "entry_id": entry_id},
            expected_error_codes=frozenset({"not_found", "unauthorized"}),
        )
    except HomeAssistantCommandError as refusal:
        if refusal.code == "unauthorized":
            entries = await client.list_config_entries()
            found = next((e for e in entries if e.get("entry_id") == entry_id), None)
        elif refusal.code != "not_found":
            raise refusal.reworded(
                f"config_entries/get_single failed: {refusal}"
            ) from refusal
    else:
        found = result.get("config_entry") if isinstance(result, dict) else None
        if not isinstance(found, dict):
            # Core answered, so this is not a missing entry: no 404, no REST.
            raise HomeAssistantAPIError(
                f"config_entries/get_single answered without a config entry: {result!r}"
            )
    if found is None:
        raise HomeAssistantAPIError(
            f"Config entry not found: {entry_id}",
            status_code=404,
        )
    return found
