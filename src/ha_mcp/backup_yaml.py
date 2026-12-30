"""YAML config backups: one key of a file (``yaml``) or the whole file (``yaml_file``).

The ``ha_mcp_tools`` services read and write the files, since the server cannot
reach Home Assistant's config directory. ``write_file`` by default rejects the
config files ``ha_config_set_yaml`` edits, so both restore through
``edit_yaml_config``.

``yaml_file`` also reads the backups from before #1579
(``.ha_mcp_tools_backups/*.bak``), which hold whole files.
"""

from __future__ import annotations

import logging
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from .backup_diff import _TEXT_KIND
from .backup_files import (
    fetch_file,
    fetch_file_as_stored,
    file_read_error_code,
    files_write_guard,
)
from .backup_manager import DomainHandler, LegacyStore
from .client.rest_client import HomeAssistantError
from .config import get_global_settings
from .tools.config_write_helpers import add_repair_issues
from .tools.helpers import extract_structured_error_reason
from .tools.tools_filesystem import call_mcp_tools_service
from .tools.util_helpers import unwrap_service_response
from .tools.yaml_extra_keys import effective_extra_yaml_write_keys

logger = logging.getLogger(__name__)


async def _fetch_yaml(client: Any, entity_id: str) -> Any:
    """Read the current YAML subtree for a ``{file}::{yaml_path}`` target.

    Delegates the round-trip subtree extraction to the ha_mcp_tools
    ``read_file`` service (its ``yaml_path`` param): the component bundles
    ``ruamel`` (so comments and HA tags like ``!secret`` / ``!include``
    survive), whereas the MCP server's runtime does not. Returns the subtree text, or None when the file or key is
    absent (new-key write — nothing to snapshot). A non-not-found read
    failure raises so the capture pipeline logs it at WARNING rather than
    silently producing no backup (the mandatory gate let this write through
    on the promise that it is backed up).
    """
    # Split on the LAST "::": yaml_path never contains "::" but a file path
    # legally can, so partitioning from the right keeps an exotic filename
    # from being mis-split into the wrong (file, key) pair.
    file, sep, yaml_path = entity_id.rpartition("::")
    if not sep or not file or not yaml_path:
        return None
    result = await call_mcp_tools_service(
        client, "read_file", {"path": file, "yaml_path": yaml_path}
    )
    if not isinstance(result, dict):
        return None
    result = unwrap_service_response(result)
    if not result.get("success", False):
        error = str(result.get("error", ""))
        if file_read_error_code(result) in {"not_found", "not_a_file"}:
            return None
        raise HomeAssistantError(f"read_file failed for {file!r}: {error}")
    # The component extracts the subtree (it has ruamel); None = key absent.
    return result.get("subtree")


async def _restore_yaml(client: Any, entity_id: str, config: Any) -> Any:
    """Re-apply a captured YAML subtree via the edit_yaml_config service.

    ``write_file`` by default rejects the config files these snapshots come
    from, so YAML restore goes through ``edit_yaml_config`` with
    ``action="replace"``.

    The operator's extra write keys (#1887) must ride along: the write that
    produced this snapshot was allowed only because of them, so omitting
    them here would make an auto-captured backup unrestorable. Note the
    asymmetry with ``disabled_packages_keys``, whose default is permissive
    and can therefore be left off.
    """
    # Split on the LAST "::" (see _fetch_yaml) so an exotic file path
    # containing "::" still restores to the right file and key.
    file, sep, yaml_path = entity_id.rpartition("::")
    if not sep or not file or not yaml_path:
        raise ValueError(f"Invalid yaml snapshot target: {entity_id!r}")
    service_data: dict[str, Any] = {
        "file": file,
        "action": "replace",
        "yaml_path": yaml_path,
        "content": str(config),
    }
    extra_keys = await effective_extra_yaml_write_keys(client, get_global_settings())
    if extra_keys:
        service_data["extra_allowed_keys"] = extra_keys
    result = await call_mcp_tools_service(client, "edit_yaml_config", service_data)
    if isinstance(result, dict):
        result = unwrap_service_response(result)
        if not result.get("success", False):
            raise HomeAssistantError(
                f"edit_yaml_config restore failed for {entity_id!r}: "
                f"{result.get('error')}"
            )
        await add_repair_issues(client, result)
    return result


async def _restore_yaml_file(client: Any, entity_id: str, config: Any) -> Any:
    """Re-write a whole YAML config file via edit_yaml_config(replace_file).

    ``entity_id`` is the config-relative file path. ``write_file`` by default
    rejects HA config files, so a whole-file restore goes through edit_yaml_config's
    ``replace_file`` action (#1579): it validates the path against the same
    allowlist and writes the content verbatim + atomically.
    """
    result = await call_mcp_tools_service(
        client,
        "edit_yaml_config",
        {
            "file": entity_id,
            "action": "replace_file",
            "yaml_path": "",
            "content": str(config),
        },
        whole_file=True,
    )
    if isinstance(result, dict):
        result = unwrap_service_response(result)
        if not result.get("success", False):
            raise HomeAssistantError(
                f"edit_yaml_config replace_file restore failed for "
                f"{entity_id!r}: {result.get('error')}"
            )
    return result


async def _list_legacy(client: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch pre-#1579 ``.bak`` backups via the component list_legacy_backups
    service.

    Returns ``(backups, unavailable_reason)``. The legacy store is
    best-effort: when the component isn't configured
    (tools entry not set up), or is missing entirely, the entry list is ``[]``
    and ``unavailable_reason`` carries the human-readable cause — a
    ``HomeAssistantError`` or any ``ToolError`` out of
    ``call_mcp_tools_service`` (all its caller-token gates included) lands
    here (also logged at debug), so the edits ``list`` still works and the
    caller can surface the degradation as a warning. So does the ``error``
    of a ``success: False`` reply, which the component logged. Genuine programming errors propagate.
    """
    try:
        result = await call_mcp_tools_service(client, "list_legacy_backups", {})
    except (HomeAssistantError, ToolError) as err:
        logger.debug("legacy backup list unavailable: %s", err)
        return [], extract_structured_error_reason(err) or str(err)
    if not isinstance(result, dict):
        return [], None
    result = unwrap_service_response(result)
    if not result.get("success", False):
        return [], str(result.get("error") or "the component could not list them")
    backups = result.get("backups")
    return (backups, None) if isinstance(backups, list) else ([], None)


async def _read_legacy(client: Any, filename: str) -> dict[str, Any]:
    """Read one legacy backup: its content and what its name decodes to.

    A missing backup raises ``FileNotFoundError``, any other failure
    ``ValueError``, as a read of the edits store does.
    """
    try:
        result = await call_mcp_tools_service(
            client, "read_legacy_backup", {"filename": filename}
        )
    except (HomeAssistantError, ToolError) as err:
        # The human reason, not str(err) verbatim: a ToolError's string is
        # the whole JSON envelope, which would reach the tool layer as an
        # unreadable JSON-in-JSON message (#1996's original symptom).
        logger.debug("legacy backup read unavailable: %s", err)
        reason = extract_structured_error_reason(err) or str(err)
        raise ValueError(f"Cannot read legacy backup {filename!r}: {reason}") from err
    if not isinstance(result, dict):
        raise ValueError(
            f"Cannot read legacy backup {filename!r}: no response for {filename!r}"
        )
    info: dict[str, Any] = unwrap_service_response(result)
    if info.get("success", False):
        return info
    if file_read_error_code(info) == "not_found":
        raise FileNotFoundError(filename)
    raise ValueError(f"Cannot read legacy backup {filename!r}: {info.get('error', '')}")


YAML_KEY = DomainHandler(
    "yaml",
    _fetch_yaml,
    _restore_yaml,
    kind=_TEXT_KIND,
    write_guard=files_write_guard,
)
YAML_FILE = DomainHandler(
    "yaml_file",
    fetch_file_as_stored,
    _restore_yaml_file,
    kind=_TEXT_KIND,
    legacy=LegacyStore(_list_legacy, _read_legacy, fetch_file),
)
