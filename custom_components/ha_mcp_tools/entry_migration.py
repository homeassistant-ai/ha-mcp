"""Config entry migrations, for both entry types."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.helpers import issue_registry as ir

from .const import (
    BUNDLED_SERVER_VERSION,
    DATA_LAST_PIP_SPEC,
    DOMAIN,
    ISSUE_OVERRIDE_REMOVED,
    OPT_PIP_SPEC,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Discard legacy package overrides and installation bookkeeping."""
    if entry.minor_version < 3:
        options = dict(entry.options)
        override = options.pop(OPT_PIP_SPEC, None)
        data = dict(entry.data)
        data.pop(DATA_LAST_PIP_SPEC, None)
        data.pop("reinstall_requested", None)
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, minor_version=3
        )
        if isinstance(override, str) and override.strip():
            # The value can hold credentials, so neither message quotes it.
            _LOGGER.warning(
                "Removed the saved server package override: HA-MCP now runs its"
                " bundled server, version %s",
                BUNDLED_SERVER_VERSION,
            )
            ir.async_create_issue(
                hass,
                DOMAIN,
                ISSUE_OVERRIDE_REMOVED,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_OVERRIDE_REMOVED,
                translation_placeholders={"version": BUNDLED_SERVER_VERSION},
            )
    return True
