"""Auto-backup of HA config domains before write/destructive operations.

Closes #1288. Captures per-entity pre-write state to a local directory.
Best-effort: failures log a WARNING but never block the underlying write.

Storage path resolution
-----------------------
``Settings.auto_backup_dir`` overrides; otherwise defaults to
``/data/ha_mcp_backups`` in the add-on (SUPERVISOR_TOKEN set + ``/data``
exists), else ``<data dir>/backups`` where the data dir is what
``utils.data_paths.get_data_dir`` resolves (``HA_MCP_CONFIG_DIR``,
``~/.ha-mcp``, or the tmpdir fallback). Snapshots under the pre-#2372 default
``${XDG_DATA_HOME:-~/.local/share}/ha_mcp/backups`` are read on request, as
``previous:<name>``.

File format
-----------
One YAML file per snapshot, named
``<domain>.<safe_entity_id>.<YYYYMMDD_HHMMSS>.yaml``::

    # ha_mcp_backup
    schema_version: 1
    domain: automation
    entity_id: kitchen_lights
    captured: 2026-05-21T15:30:00+00:00
    tool: ha_config_set_automation
    config:
      alias: Kitchen lights
      trigger: ...

``.recreated/`` beside the snapshots holds what ``Replacement`` records.

Domains
-------
The engine knows no backup domain. ``DomainHandler`` is the seam: a domain's
fetch, its restore and the rules in which it differs from the engine's defaults
live in that domain's module, and ``backup_handlers`` lists them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .backup_engine.restore import RestoreMixin
from .config import get_global_settings

if TYPE_CHECKING:
    from .server import HomeAssistantSmartMCPServer


class BackupManager(RestoreMixin):
    """Per-entity snapshot manager. One instance per server, cached on client."""


# --------------------------- attach to client -------------------------------


def get_backup_manager(client: Any, settings: Any) -> BackupManager:
    """Get-or-create the singleton BackupManager attached to ``client``.

    Stored on the client object so tools that share a client share one
    manager (and one set of per-entity locks). Rebuilds when the
    ``settings`` object identity differs from the cached manager's —
    runtime env-var changes that reset the global settings singleton
    (see ``config.reset_global_settings``) yield a fresh ``settings``
    instance, which forces a manager rebuild so new settings take effect.
    Active guards, capture locks and restore pins survive that replacement.
    """
    mgr = getattr(client, "_auto_backup_manager", None)
    if not isinstance(mgr, BackupManager) or mgr._settings is not settings:
        previous = mgr
        mgr = BackupManager(settings, client)
        if isinstance(previous, BackupManager):
            mgr._entry_admission_state = previous._entry_admission_state
            mgr._entry_write_locks = previous._entry_write_locks
            mgr._entry_write_owners = previous._entry_write_owners
            mgr._locks = previous._locks
            mgr._protected_snapshot_names = previous._protected_snapshot_names
            mgr._snapshot_pin_lock = previous._snapshot_pin_lock
        # The one link to the domains, which import this module.
        from .backup_handlers import register_default_handlers

        register_default_handlers(mgr)
        try:
            client._auto_backup_manager = mgr
        except AttributeError, TypeError:
            # Read-only client (e.g. a slotted mock) — manager still works,
            # just isn't cached.
            pass
    return mgr


def backup_manager_for_server(
    server: HomeAssistantSmartMCPServer | None,
) -> BackupManager | None:
    """Resolve the edit-backup manager shared by settings routes."""
    settings = get_global_settings()
    client = getattr(server, "client", None)
    return get_backup_manager(client, settings) if client is not None else None
