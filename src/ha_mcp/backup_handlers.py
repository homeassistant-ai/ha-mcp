"""The backup domains, assembled: one line per domain.

``get_backup_manager`` registers these with each manager it builds. A domain's
own module holds everything else about it.
"""

from __future__ import annotations

from . import (
    backup_automations,
    backup_blueprints,
    backup_calendar,
    backup_dashboard_resources,
    backup_dashboards,
    backup_devices,
    backup_entities,
    backup_files,
    backup_groups,
    backup_helpers,
    backup_integrations,
    backup_registry_items,
    backup_scenes,
    backup_scripts,
    backup_subentries,
    backup_todo,
    backup_yaml,
    backup_zones,
)
from .backup_manager import BackupManager

_HANDLERS = (
    backup_automations.HANDLER,
    backup_scripts.HANDLER,
    backup_scenes.HANDLER,
    backup_dashboards.HANDLER,
    backup_dashboard_resources.HANDLER,
    backup_registry_items.LABEL,
    backup_registry_items.CATEGORY,
    backup_registry_items.AREA_OR_FLOOR,
    backup_groups.HANDLER,
    backup_calendar.HANDLER,
    backup_zones.HANDLER,
    backup_todo.HANDLER,
    backup_entities.HANDLER,
    backup_devices.HANDLER,
    backup_integrations.HANDLER,
    backup_files.HANDLER,
    backup_yaml.YAML_KEY,
    backup_yaml.YAML_FILE,
    backup_subentries.HANDLER,
)
_FAMILIES = (backup_helpers.FAMILY, backup_blueprints.FAMILY)


def register_default_handlers(manager: BackupManager) -> None:
    for handler in _HANDLERS:
        manager.register(handler)
    for family in _FAMILIES:
        manager.register_family(family)
