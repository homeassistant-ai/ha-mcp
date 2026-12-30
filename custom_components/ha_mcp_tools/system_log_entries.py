"""Attribute Core's stored system-log entries to integrations.

Two sources name them: the loggers in Core's integration manifests, and the
installed frontend's Logs page, which also reads the file an entry was logged
from. Its dialog for an entry is shown on a page host (``page_host``): the
integration is the one whose manifest it would ask Core for; the request is
read, not sent.
"""

import asyncio
import logging
import re
import time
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
from homeassistant.util.json import json_loads

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_build import unreadable
from .page_host import HostedPage, kept_page, nothing_asked

if TYPE_CHECKING:
    from .frontend_build import FrontendBuild

_DIALOG = "src/panels/config/logs/dialog-system-log-detail.ts"
# The dialog's page loads at the first read, and again once it was closed as
# idle; a log read does not wait for it longer than this, and one soon after
# finds it loaded.
_ATTRIBUTION_SECONDS = 10
_SHOWN = {"states": {}, "config": {"components": []}, "language": "en"}


def _sample() -> dict[str, Any]:
    """A row as Core's system log keeps one, logged by the system log itself."""
    from homeassistant.components import system_log

    record = logging.LogRecord(
        system_log.__name__, logging.ERROR, system_log.__file__, 1, "sample", None, None
    )
    return system_log.LogEntry(record, re.compile("")).to_dict()


class _LogDialog(HostedPage):
    """The Logs page's dialog for one entry."""

    def __init__(self, build: FrontendBuild) -> None:
        super().__init__(build, _DIALOG)
        self._asked: list[str] = []
        try:
            # A dialog that does not ask for this one's manifest names none.
            if self.integrations([_sample()]) != ["system_log"]:
                raise unreadable(_DIALOG)
        except BaseException:
            self.close()
            raise

    def _manifest_asked(self, sent: str) -> str:
        message = json_loads(sent)
        assert isinstance(message, dict)
        if message["type"] == "manifest/get":
            self._asked.append(str(message["integration"]))
        return nothing_asked(sent)

    def integrations(self, rows: list[dict[str, Any]]) -> list[str | None]:
        """The integration whose manifest the dialog asks for with each row."""
        self.show("dialog-system-log-detail", _SHOWN, self._manifest_asked)
        named: list[str | None] = []
        for row in rows:
            self._asked.clear()
            self.call("__showAsDialog", {"item": row})
            self.settle()
            named.append(self._asked[0] if self._asked else None)
        return named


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
    return kept_page(build, _LogDialog).use(
        time.monotonic() + _ATTRIBUTION_SECONDS, lambda page: page.integrations(rows)
    )


async def _frontend_domains(
    hass: HomeAssistant, rows: list[dict[str, Any]]
) -> tuple[list[str | None], str | None]:
    """The frontend's integration for each row, or why it cannot name them now.

    Logs are read when Core has just started, which is when the frontend's code
    is still being indexed, so this does not wait for the index, and waits at
    most ``_ATTRIBUTION_SECONDS`` for the dialog.
    """
    try:
        build = await cd.async_frontend_build(hass, timeout=0)
        async with asyncio.timeout(_ATTRIBUTION_SECONDS):
            return await hass.async_add_executor_job(_attribute, build, rows), None
    except TimeoutError:
        reason = "The installed frontend's Logs page is still being read"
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
