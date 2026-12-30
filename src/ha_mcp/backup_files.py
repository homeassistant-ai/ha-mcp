"""File backups: a file's whole text, read and written by the ``ha_mcp_tools``
services, since the server cannot reach Home Assistant's config directory."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any

from .backup_diff import _TEXT_KIND
from .backup_manager import DomainHandler
from .client.rest_client import HomeAssistantError
from .tools.auto_backup import PathNotAllowedError
from .tools.tools_filesystem import call_mcp_tools_service
from .tools.util_helpers import unwrap_service_response
from .utils.registry_update_lock import registry_update_lock


def file_read_error_code(result: dict[str, Any]) -> str | None:
    """The ``error_code`` of a failed file service reply."""
    code = result.get("error_code")
    return code if isinstance(code, str) else None


async def fetch_file(
    client: Any, entity_id: str, *, keep_line_endings: bool = False
) -> Any:
    """Read a file's current content via the read_file service.

    ``entity_id`` is the file path. Returns the content string, or None
    when the file does not exist — a brand-new write has no prior content
    to snapshot, so capture skips (same as creating a new entity). A
    binary file also returns None: snapshots store text only, so capture
    skips it instead of blocking the write or delete. Other read failures
    raise so the capture pipeline logs them at WARNING.
    """
    service_data: dict[str, Any] = {"path": entity_id}
    if keep_line_endings:
        service_data["keep_line_endings"] = True
    result = await call_mcp_tools_service(client, "read_file", service_data)
    if not isinstance(result, dict):
        return None
    result = unwrap_service_response(result)
    if result.get("success", False):
        content = result.get("content")
        return content if isinstance(content, str) else None
    error = str(result.get("error", ""))
    code = file_read_error_code(result)
    if code in {"not_found", "not_a_file", "binary_file"}:
        return None
    if code == "path_not_allowed":
        raise PathNotAllowedError(
            entity_id,
            error,
            custom_path_allowed=result["custom_path_allowed"],
            volume_roots=result["volume_roots"],
        )
    raise HomeAssistantError(f"read_file failed for {entity_id!r}: {error}")


async def _restore_file(client: Any, entity_id: str, config: Any) -> Any:
    """Re-write a file's captured content via the write_file service."""
    result = await call_mcp_tools_service(
        client,
        "write_file",
        {
            "path": entity_id,
            "content": str(config),
            "overwrite": True,
            "create_dirs": True,
        },
        whole_file=True,
    )
    if isinstance(result, dict):
        result = unwrap_service_response(result)
        if not result.get("success", False):
            raise HomeAssistantError(
                f"write_file restore failed for {entity_id!r}: {result.get('error')}"
            )
    return result


async def fetch_file_as_stored(client: Any, entity_id: str) -> Any:
    """``fetch_file`` for a snapshot: CRLF stays CRLF, so a restore is exact."""
    return await fetch_file(client, entity_id, keep_line_endings=True)


def files_write_guard(
    _manager: Any, _client: Any, _entity_id: str
) -> AbstractAsyncContextManager[Any]:
    """One lock for every file rather than one per path, because a link and its
    target are the same file under two names. YAML edits take it as well: a
    theme file is written by both ha_config_set_yaml and ha_write_file, and two
    snapshots taken before either write would let a restore of the later one
    remove the earlier change."""
    return registry_update_lock("file", "all_files")


HANDLER = DomainHandler(
    "file",
    fetch_file_as_stored,
    _restore_file,
    kind=_TEXT_KIND,
    write_guard=files_write_guard,
)
