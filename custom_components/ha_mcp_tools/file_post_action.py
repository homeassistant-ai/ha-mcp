"""What Home Assistant needs after a file write or delete.

The write_file and edit_file services reload themes and custom templates the
way ``frontend.reload_themes`` and ``homeassistant.reload_custom_templates``
would, name a custom template Core's loader does not hold after the reload,
say when Core's HTTP server has no ``/local/`` route for a ``www/`` file, and
name the YAML dashboards Core serves from a ``dashboards/`` file. The
delete_file service reloads the same way and names the YAML dashboards and the
``/local/`` or ``/hacsfiles/`` dashboard resources that still load the file.
"""

from __future__ import annotations

import logging
import os
import posixpath
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from homeassistant.components.system_log import DOMAIN as SYSTEM_LOG
from homeassistant.const import SERVICE_RELOAD
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.loader import LoaderError, async_get_integration

from .custom_cards import _RESOURCE_PREFIXES

_LOGGER = logging.getLogger(__name__)

_YAML_SUFFIXES = (".yaml", ".yml")


async def reload_after_edit(
    hass: HomeAssistant, domain: str, service: str
) -> dict[str, Any]:
    """Call a reload service and report it as ``post_action``."""
    reload_service = f"{domain}.{service}"
    try:
        await hass.services.async_call(domain, service, {}, blocking=True)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("%s failed after a file change: %s", reload_service, err)
        return {
            "post_action": "reload_available",
            "reload_service": reload_service,
            "reload_error": str(err),
        }
    return {"post_action": "reload_performed", "reload_service": reload_service}


async def reload_yaml_key(
    hass: HomeAssistant, top_key: str, platforms: list[str]
) -> dict[str, Any]:
    """Run the reloads Core has for an edited YAML key and report what Home
    Assistant said while they ran.

    The candidates are the key's integration and every platform the edit
    writes or drops whose integration provides that key's platform: a
    template sensor under ``sensor:`` is reloaded by ``template.reload``, a
    ``platform: homeassistant`` scene by ``scene.reload``.
    When no candidate has a reload, or a changed platform has none, the edit
    waits for a restart, after the reloads that do exist. ``reload_error`` names each
    reload that failed. ``repair_domains`` are the candidates, whose repairs
    the server reads from Core's ``repairs/list_issues`` after the reload.
    ``reload_log`` holds the ``system_log/list`` rows of Core's log (warnings
    and errors, from any integration) that changed while the reload ran; Core
    merges repeats of one source into one entry, so an entry can carry earlier
    messages and the level of its first one.
    """
    domain = cv.domain_key(top_key)
    domains = [domain] + [
        p for p in dict.fromkeys(platforms) if await _provides(hass, p, domain)
    ]
    reloads = [d for d in domains if hass.services.has_service(d, SERVICE_RELOAD)]
    if not reloads:
        return {"post_action": "restart_required"}
    started = time.time()
    results = [await reload_after_edit(hass, d, SERVICE_RELOAD) for d in reloads]
    errors = [
        f"{r['reload_service']}: {r['reload_error']}"
        for r in results
        if "reload_error" in r
    ]
    # A changed platform without a reload stays inactive until a restart.
    # Core has no homeassistant.reload: the key's own reload (scene.reload)
    # reloads its ``platform: homeassistant`` entries.
    if any(
        d not in reloads and not (d == "homeassistant" and domain in reloads)
        for d in domains[1:]
    ):
        post_action = "restart_required"
    elif errors:
        post_action = "reload_available"
    else:
        post_action = "reload_performed"
    result: dict[str, Any] = {
        "post_action": post_action,
        "reload_service": ", ".join(r["reload_service"] for r in results),
        "repair_domains": domains,
    }
    if errors:
        result["reload_error"] = "; ".join(errors)
    if (log := hass.data.get(SYSTEM_LOG)) is not None:
        result["reload_log"] = [
            entry for entry in log.records.to_list() if entry["timestamp"] >= started
        ]
    return result


async def _provides(hass: HomeAssistant, integration: str, domain: str) -> bool:
    """Whether ``integration`` has a ``domain`` platform, as a ``platform:``
    entry under ``domain`` needs (a wrong one must not reload that integration)."""
    try:
        found = await async_get_integration(hass, integration)
    except LoaderError:
        return False
    return bool(found.platforms_exists((domain,)))


async def _custom_template_action(hass: HomeAssistant, rel_path: str) -> dict[str, Any]:
    """Reload Core's custom templates and say if its loader skipped this file."""
    from homeassistant.helpers.template import _get_hass_loader

    result = await reload_after_edit(hass, "homeassistant", "reload_custom_templates")
    name = posixpath.relpath(rel_path, "custom_templates")
    if "reload_error" not in result and name not in _get_hass_loader(hass).sources:
        result["warnings"] = [
            (
                f"Home Assistant's template loader holds no {name} after the "
                "reload, so templates cannot import it."
            )
        ]
    return result


def _dashboards_using(
    hass: HomeAssistant, abs_path: str
) -> list[dict[str, Any]] | None:
    """Core's rows for the YAML dashboards served from ``abs_path``.

    None when Core's dashboards cannot be read, so nothing was checked.
    """
    from .websocket_api.dashboards import (
        _dashboard_list_rows,
        _lovelace_dashboards_map,
    )

    dashboards = _lovelace_dashboards_map(hass)
    if dashboards is None:
        return None
    wanted = os.path.normpath(abs_path)
    using = {
        url_path
        for url_path, dashboard in dashboards.items()
        if isinstance(getattr(dashboard, "path", None), str)
        and os.path.normpath(dashboard.path) == wanted
    }
    return [row for row in _dashboard_list_rows(dashboards) if row["url_path"] in using]


def _dashboard_action(hass: HomeAssistant, rel_path: str) -> dict[str, Any]:
    rows = _dashboards_using(hass, hass.config.path(rel_path))
    if rows is None:
        return {}
    if rows:
        # No reload: LovelaceYAML rereads the file once it is newer than its cache.
        return {"dashboards": rows}
    return {
        "warnings": [
            (
                f"No YAML dashboard names {rel_path} as its file (files a dashboard "
                "!includes were not checked); ha_config_set_yaml adds one under "
                "yaml_path 'lovelace.dashboards.<url_path>'."
            )
        ]
    }


def _config_relative(hass: HomeAssistant, abs_path: str) -> str | None:
    """``abs_path`` relative to the config directory, or None outside it."""
    config_dir = os.path.normpath(hass.config.config_dir)
    try:
        relative = os.path.relpath(os.path.normpath(abs_path), config_dir)
    except ValueError:  # another drive on Windows
        return None
    if relative == os.curdir or relative.split(os.sep, 1)[0] == os.pardir:
        return None
    return relative


def _config_path(hass: HomeAssistant, rel_path: str) -> str | None:
    """``rel_path`` normalized and relative to the config directory.

    An absolute path counts only inside the config directory, by its relative
    path there: elsewhere it is a HAOS sibling volume or a custom directory,
    which Core does not load from (None).
    """
    if os.path.isabs(rel_path) or rel_path.startswith("/"):
        inside = _config_relative(hass, rel_path)
        if inside is None:
            return None
        rel_path = inside
    return posixpath.normpath(rel_path.replace("\\", "/"))


def _local_served(hass: HomeAssistant) -> bool:
    """Whether Core serves ``/local/``; True when its HTTP server is not set up."""
    http = getattr(hass, "http", None)
    return http is None or any(
        resource.canonical == "/local" for resource in http.app.router.resources()
    )


def _resource_config_path(url: Any) -> str | None:
    """The config-relative file a same-origin resource URL serves, else None.

    Reads the URL as Core's ``_async_warn_missing_local_resources`` reads
    ``/local/`` URLs, and maps ``/hacsfiles/`` as ``custom_cards`` does.
    """
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        return None
    path = posixpath.normpath(unquote(parts.path))
    for prefix, folder in _RESOURCE_PREFIXES:
        if path.startswith(prefix):
            return f"{folder}/{path[len(prefix) :]}"
    return None


async def _resources_loading(hass: HomeAssistant, rel_path: str) -> list[str] | None:
    """URLs of the dashboard resources that load ``rel_path``.

    [] without a Lovelace resource collection; None when it could not be read.
    """
    from .websocket_api.dashboards import _lovelace_container

    resources = getattr(_lovelace_container(hass), "resources", None)
    if resources is None:
        return []
    try:
        await resources.async_get_info()  # loads a storage-mode collection
    except Exception:
        _LOGGER.warning("Could not read dashboard resources", exc_info=True)
        return None
    return [
        item["url"]
        for item in resources.async_items()
        if _resource_config_path(item.get("url")) == rel_path
    ]


async def after_file_write(hass: HomeAssistant, rel_path: str) -> dict[str, Any]:
    """Response fields for a file written at ``rel_path``; empty when none apply."""
    normalized = _config_path(hass, rel_path)
    if normalized is None:
        return {}
    top = normalized.split("/", 1)[0]
    if top == "themes" and normalized.endswith(_YAML_SUFFIXES):
        return await reload_after_edit(hass, "frontend", "reload_themes")
    if top == "custom_templates":
        return await _custom_template_action(hass, normalized)
    if normalized.endswith(_YAML_SUFFIXES):
        if top == "dashboards":
            return _dashboard_action(hass, normalized)
        if rows := _dashboards_using(hass, hass.config.path(normalized)):
            return {"dashboards": rows}
    if top == "www" and not _local_served(hass):
        return {
            "warnings": [
                (
                    "Home Assistant's HTTP server has no /local/ route, so "
                    f"/local/{normalized[4:]} is not served; check again after "
                    "ha_restart."
                )
            ]
        }
    return {}


async def after_file_delete(hass: HomeAssistant, rel_path: str) -> dict[str, Any]:
    """Response fields for a file deleted at ``rel_path``; empty when none apply."""
    normalized = _config_path(hass, rel_path)
    if normalized is None:
        return {}
    top = normalized.split("/", 1)[0]
    if top == "themes" and normalized.endswith(_YAML_SUFFIXES):
        return await reload_after_edit(hass, "frontend", "reload_themes")
    if top == "custom_templates" and normalized.endswith(".jinja"):
        return await reload_after_edit(hass, "homeassistant", "reload_custom_templates")
    if normalized.endswith(_YAML_SUFFIXES):
        rows = _dashboards_using(hass, hass.config.path(normalized))
        if rows:
            names = ", ".join(str(row["url_path"]) for row in rows)
            return {
                "warnings": [
                    (
                        f"The YAML dashboards {names} name {normalized} as their file "
                        "and fail to load until it is restored or their lovelace: "
                        "dashboards: entry is removed."
                    )
                ]
            }
    if top == "www":
        urls = await _resources_loading(hass, normalized)
        if urls is None:
            return {
                "warnings": [
                    (
                        "The dashboard resources could not be read, so whether one "
                        f"still loads {normalized} is unknown; the Home Assistant log "
                        "has the error."
                    )
                ]
            }
        if urls:
            return {
                "warnings": [
                    (
                        f"The dashboard resources {', '.join(urls)} load {normalized} "
                        "and fail in the browser until it is restored or they are "
                        "removed (ha_config_delete_dashboard_resource)."
                    )
                ]
            }
    return {}
