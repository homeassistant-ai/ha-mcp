"""Attribute Core's stored system-log entries to integrations.

Two sources name them: the loggers in Core's integration manifests, and the
installed frontend's own rule for its Logs page (``getLoggedErrorIntegration``),
which also reads the file an entry was logged from.
"""

import asyncio
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.loader import (
    PACKAGE_BUILTIN,
    PACKAGE_CUSTOM_COMPONENTS,
    Integration,
    IntegrationNotFound,
    async_get_integration,
    async_get_integrations,
)
from homeassistant.setup import async_get_loaded_integrations

from . import card_definitions as cd
from .component_command import ComponentCommand

if TYPE_CHECKING:
    from .frontend_build import FrontendBuild

_SOURCE = "src/data/system_log.ts"
# The first run also reads the frontend's source maps; a log read does not wait
# for that longer than this, and the next one finds it done.
_ATTRIBUTION_SECONDS = 1


def _package_domains(names: Iterable[str]) -> set[str]:
    """The domains whose packages these logger names sit in."""
    domains = set()
    for name in names:
        for package in (PACKAGE_CUSTOM_COMPONENTS, PACKAGE_BUILTIN):
            if name.startswith(f"{package}."):
                domains.add(name.removeprefix(f"{package}.").partition(".")[0])
    return domains


def _attribute(build: FrontendBuild, rows: list[dict[str, Any]]) -> list[str | None]:
    """The integration the frontend's Logs page names for each row."""
    module_id = build.module_at(_SOURCE)
    # Of the module's exports only this one takes a path apart.
    name = (
        build.export_where(module_id, lambda code: ".split(" in code)
        if module_id
        else None
    )
    if module_id is None or name is None:
        raise HomeAssistantError(
            "The installed frontend's rule for a log entry's integration was not found"
        )
    rule = build.export_definitions(module_id)[name]
    named: list[str | None] = build.run_expression(
        module_id, f"rows=>rows.map({rule})", rows
    )
    return named


async def _frontend_domains(
    hass: HomeAssistant, rows: list[dict[str, Any]]
) -> tuple[list[str | None], str | None]:
    """The frontend's integration for each row, or why it cannot name them now.

    Logs are read when Core has just started, which is when the frontend's code
    is still being indexed, so this does not wait for the index, and waits at
    most ``_ATTRIBUTION_SECONDS`` for the rule.
    """
    waiting_for = "code is still being indexed"
    try:
        async with asyncio.timeout(0):
            build = await cd.async_frontend_build(hass)
        waiting_for = "rule for it is still being read"
        async with asyncio.timeout(_ATTRIBUTION_SECONDS):
            return await hass.async_add_executor_job(_attribute, build, rows), None
    except TimeoutError:
        reason = f"The installed frontend's {waiting_for}"
    except (HomeAssistantError, ValueError) as exc:
        reason = str(exc)
    return [None] * len(rows), reason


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
    shown, reason = await _frontend_domains(hass, rows)
    try:
        prefixes = await integration_loggers(
            hass, selected, (row["name"] for row in rows)
        )
    except IntegrationNotFound as exc:
        return {"error": str(exc)}
    wanted = {domain for domain in shown if domain and selected in (None, domain)}
    known = {
        domain
        for domain, found in (await async_get_integrations(hass, wanted)).items()
        if isinstance(found, Integration)
    }
    entries = [
        {
            **row,
            "integrations": sorted(
                {*logger_domains(row["name"], prefixes), *(known & {domain})}
            ),
        }
        for row, domain in zip(rows, shown, strict=True)
    ]
    if selected:
        entries = [entry for entry in entries if selected in entry["integrations"]]
    return {"entries": entries, **({"unattributed_reason": reason} if reason else {})}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="system_log_entries",
        schema={
            vol.Optional("integration"): str,
        },
        handler=_entries,
    ),
)
