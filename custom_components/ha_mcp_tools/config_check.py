"""The configuration check a YAML write answers with.

A write can succeed while Home Assistant loads less than the file says. Core's
check reports a configuration that does not load as an error, a configuration
of an integration or platform it refuses as a warning (an error when the
frontend depends on the integration), and an automation or script it refuses by
its validation status: Core loads it as an unavailable entity, with the
validation error and its field paths.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import check_config

_LOGGER = logging.getLogger(__name__)


async def run_config_check(hass: HomeAssistant, rel_path: str) -> dict[str, Any]:
    """Validate the whole HA config after a write and return fields to merge
    into the write response: ``config_check`` is ``ok``, ``warnings`` (Home
    Assistant does not load all of it), ``errors`` (with the warnings and items
    alongside, if any) or ``unavailable``.

    The ``homeassistant.check_config`` *service* is deliberately not used: it
    is registered with ``SupportsResponse.NONE`` and signals errors only by
    raising, so a response-returning call to it always failed and the check
    never actually ran (#1660).

    Never raises: a check that cannot run surfaces as
    ``config_check: "unavailable"`` rather than failing an already-completed
    write.
    """
    try:
        res = await check_config.async_check_ha_config_file(hass)
    except Exception as check_err:  # noqa: BLE001
        _LOGGER.warning(
            "Config check unavailable after editing %s: %s", rel_path, check_err
        )
        return {"config_check": "unavailable", "config_check_error": str(check_err)}
    result: dict[str, Any] = {}
    if res.errors:
        result["config_check_errors"] = res.error_str
    if res.warnings:
        result["config_check_warnings"] = res.warning_str
    if result:
        _LOGGER.warning("Config check after editing %s: %s", rel_path, result)
    # Left out of the line above: the items name a script by key and an
    # automation by config id. Core's own validation still logs the items it
    # refuses (e.g. "Script with object id ... has been disabled", or "Script
    # with alias ..." when the item has one).
    if invalid := _invalid_items(res):
        result["config_check_invalid_items"] = invalid
    if res.errors:
        result["config_check"] = "errors"
    elif result:
        result["config_check"] = "warnings"
    else:
        result["config_check"] = "ok"
    return result


def _invalid_items(res: check_config.HomeAssistantConfig) -> list[dict[str, Any]]:
    """The automations and scripts Core loads as unavailable entities, by
    validation status."""
    items = [("automation", item.get("id"), item) for item in res.get("automation", [])]
    items += [("script", key, item) for key, item in res.get("script", {}).items()]
    return [
        {
            "domain": domain,
            "id": item_id,
            "alias": item.get("alias"),
            "validation_status": str(item.validation_status),
            "validation_error": item.validation_error,
        }
        for domain, item_id, item in items
        if getattr(item, "validation_status", "ok") != "ok"
    ]
