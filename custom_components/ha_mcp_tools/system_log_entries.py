"""Attribute Core's stored system-log entries to integrations.

Core's loader names them: an entry belongs to the integrations it was logged
under (their package, and the loggers in their manifest) and to the one whose
package holds the file it was logged from.
"""

from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Any

import homeassistant
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.loader import (
    PACKAGE_BUILTIN,
    PACKAGE_CUSTOM_COMPONENTS,
    Integration,
    IntegrationNotFound,
    async_get_integration,
    async_get_integrations,
)
from homeassistant.setup import async_get_loaded_integrations

from .component_command import ComponentCommand


def _package_domains(names: Iterable[str]) -> set[str]:
    """The domains whose packages these logger names sit in."""
    domains = set()
    for name in names:
        for package in (PACKAGE_CUSTOM_COMPONENTS, PACKAGE_BUILTIN):
            if name.startswith(f"{package}."):
                domains.add(name.removeprefix(f"{package}.").partition(".")[0])
    return domains


def _file_modules(source: str) -> list[str]:
    """The modules the file an entry was logged from may be. Core's system log
    names a file of Home Assistant's own package or of the configuration
    directory from there, and any other file by its whole path."""
    path = PurePosixPath(source)
    if path.is_absolute() or path.suffix != ".py":
        return []
    module = ".".join(path.with_suffix("").parts)
    return [module, f"{homeassistant.__name__}.{module}"]


async def integration_loggers(
    hass: HomeAssistant, selected: str | None = None, names: Iterable[str] = ()
) -> dict[str, set[str]]:
    """Logger prefixes of the loaded integrations and of those ``names`` log from.

    An integration whose setup failed is not loaded, and its log lines are the
    ones being looked for. With ``selected``, only that integration's prefixes
    are returned, and it not existing raises.
    """
    loaded = set(async_get_loaded_integrations(hass))
    domains = {selected} if selected else loaded | _package_domains(names)
    prefixes: dict[str, set[str]] = {}
    for domain in domains:
        try:
            integration = await async_get_integration(hass, domain)
        except IntegrationNotFound:
            if domain == selected:
                raise
            continue
        for name in (integration.pkg_path, *(integration.loggers or ())):
            prefixes.setdefault(name, set()).add(domain)
    return prefixes


def logger_domains(name: str, prefixes: dict[str, set[str]]) -> list[str]:
    matches: set[str] = set()
    while name:
        matches.update(prefixes.get(name, ()))
        name = name.rpartition(".")[0]
    return sorted(matches)


async def _entries(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    from homeassistant.components.system_log.const import DOMAIN

    rows = hass.data[DOMAIN].records.to_list()
    selected = msg.get("integration")
    try:
        prefixes = await integration_loggers(
            hass, selected, (row["name"] for row in rows)
        )
    except IntegrationNotFound as exc:
        return {"error": str(exc)}
    logged_from = [_package_domains(_file_modules(row["source"][0])) for row in rows]
    wanted = {
        domain
        for domains in logged_from
        for domain in domains
        if selected in (None, domain)
    }
    known = {
        domain
        for domain, found in (await async_get_integrations(hass, wanted)).items()
        if isinstance(found, Integration)
    }
    entries = [
        {
            **row,
            "integrations": sorted(
                {*logger_domains(row["name"], prefixes), *(known & domains)}
            ),
        }
        for row, domains in zip(rows, logged_from, strict=True)
    ]
    if selected:
        entries = [entry for entry in entries if selected in entry["integrations"]]
    return {"entries": entries}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="system_log_entries",
        schema={
            vol.Optional("integration"): str,
        },
        handler=_entries,
    ),
)
