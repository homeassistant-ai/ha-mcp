"""The scripts, scenes and automations a config file defines, for
``ha_mcp_tools/config_file_items``.

ha-mcp's enforce mode refuses to read or edit a file that defines a hidden
item. ``!include``, ``!include_dir_*`` and packages can put a definition, or
part of one, in any file, and only Core's loader knows which: it names the file
it read each string, mapping and list from (``__config_file__``). So the
component loads the configuration with Core's loader and names the items whose
definition draws on a requested file. A file Core does not load defines
nothing.

The configuration is loaded the way ``yaml_find`` loads it, without Core's
package merge: merging sets up each package's integrations, logs their errors
on every load, and drops packages Core rejects.
"""

from __future__ import annotations

import functools
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import probatio
import voluptuous as vol
import yaml  # type: ignore[import-untyped]
from annotatedyaml import SECRET_YAML, Secrets, YAMLException
from homeassistant.components.frontend import CONF_THEMES
from homeassistant.components.frontend import DOMAIN as FRONTEND_DOMAIN
from homeassistant.components.frontend.helpers import THEME_SCHEMA
from homeassistant.config import (
    YAML_CONFIG_FILE,
    extract_domain_configs,
    load_yaml_config_file,
    merge_packages_config,
)
from homeassistant.const import CONF_ID, CONF_PACKAGES
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.yaml import load_yaml

from .component_command import ComponentCommand
from .const import TAILED_LOG_FILES

_LOGGER = logging.getLogger(__name__)

# Scripts are keyed by their key, scenes and automations by their config id.
_DOMAINS = ("automation", "scene", "script")
# Core writes its logs and never loads them; a secret's value carries
# secrets.yaml's name into every item using it, and that read is masked.
_NEVER_DEFINES = TAILED_LOG_FILES | {SECRET_YAML}
# What Core's loader raises for a configuration that does not load: a YAML
# error or missing include or secret (annotatedyaml's YAMLException is not a
# HomeAssistantError), a top level that is no mapping, an include loop.
_LOAD_ERRORS = (HomeAssistantError, YAMLException, OSError, RecursionError)


async def _load(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    paths = [
        p
        for p in msg["paths"]
        if os.path.normpath(p) not in _NEVER_DEFINES  # noqa: ASYNC240
    ]
    if not paths:
        return {domain: [] for domain in _DOMAINS}
    return await hass.async_add_executor_job(_items_in, hass.config.config_dir, paths)


def _items_in(config_dir: str, paths: list[str]) -> dict[str, Any]:
    """Per domain, the items whose definition reads any of ``paths``, or
    ``{"error": ...}`` when the configuration does not load."""
    try:
        conf = load_yaml_config_file(
            os.path.join(config_dir, YAML_CONFIG_FILE), Secrets(Path(config_dir))
        )
    except _LOAD_ERRORS as err:
        # A YAML error, a missing include or an include loop alike leave the
        # files unchecked; the caller refuses the call unless it can repair
        # the configuration (a whole-file write, confirmed delete or restore).
        # Only the load answers so: a walk that fails raises, and is refused.
        return {"error": str(err) or type(err).__name__}
    real = functools.cache(os.path.realpath)
    wanted = {real(os.path.join(config_dir, path)) for path in paths}
    found: dict[str, set[str]] = {domain: set() for domain in _DOMAINS}
    for domain, key, body in _definitions(conf):
        if any(real(name) in wanted for name in _files(body)):
            found[domain].add(key)
    return {domain: sorted(keys) for domain, keys in found.items()}


async def package_file_loaded(hass: HomeAssistant, path: str) -> bool:
    """Whether a package of the configuration is ``path``, by Core's loader:
    the file a package's own keys come from, not one included deeper.

    A configuration that does not load answers True: nothing tells whether the
    file is read, and a write to it may be the repair. So does a file with
    no keys while a package is an empty mapping: an inline ``{}`` and an
    included file with no keys are both named after the including file, so they
    cannot be told apart.
    """
    return await hass.async_add_executor_job(
        _package_reads, hass.config.config_dir, path
    )


def _package_reads(config_dir: str, path: str) -> bool:
    try:
        conf = load_yaml_config_file(
            os.path.join(config_dir, YAML_CONFIG_FILE), Secrets(Path(config_dir))
        )
    except _LOAD_ERRORS as err:
        _LOGGER.debug("Cannot tell whether a package reads %s: %s", path, err)
        return True
    packages = _packages(conf)
    target = os.path.realpath(os.path.join(config_dir, path))
    # An empty package mapping (inline {} or an included file with no keys) is
    # named after the including file.
    if any(
        not package and hasattr(package, "__config_file__")
        for package in packages.values()
    ) and _empty(target):
        return True
    return any(
        os.path.realpath(getattr(key, "__config_file__", "")) == target
        for package in packages.values()
        if isinstance(package, dict)
        for key in package
    )


async def theme_refusal(hass: HomeAssistant, name: str) -> str | None:
    """Why Core's theme schema drops the theme ``name``; None when Core keeps
    it or the configuration does not load. Core logs such a theme and leaves
    it out of the frontend's themes (``frontend.helpers.validate_themes``)."""
    conf = await _merged_config(hass, name)
    frontend = conf.get(FRONTEND_DOMAIN) if conf else None
    themes = frontend.get(CONF_THEMES) if isinstance(frontend, dict) else None
    if not isinstance(themes, dict) or name not in themes:
        return None
    try:
        THEME_SCHEMA(themes[name])
    except probatio.Invalid as err:
        return str(err)
    return None


async def themes_read_from(hass: HomeAssistant, path: str) -> set[str] | None:
    """The themes Core reads from ``path``: the names under ``frontend:
    themes:``, once Core merged the packages into the configuration, whose
    leaves in that file Core kept. None when the configuration does not load."""
    conf = await _merged_config(hass, path)
    if conf is None:
        return None
    return await hass.async_add_executor_job(
        _themes_read_from, conf, hass.config.config_dir, path
    )


async def _merged_config(hass: HomeAssistant, subject: str) -> dict[str, Any] | None:
    """The configuration as Core loads it, packages merged; None when it does
    not load. ``subject`` names what was being looked up, for the log."""
    config_dir = hass.config.config_dir
    try:
        conf = await hass.async_add_executor_job(
            load_yaml_config_file,
            os.path.join(config_dir, YAML_CONFIG_FILE),
            Secrets(Path(config_dir)),
        )
        core = conf.get(HOMEASSISTANT_DOMAIN)
        packages = core.get(CONF_PACKAGES) if isinstance(core, dict) else None
        # Core's own merge; the package errors it logs were logged at startup.
        # It fails outright where a package gives a mapping for a scalar.
        await merge_packages_config(hass, conf, packages or {}, lambda *_: None)
    except (*_LOAD_ERRORS, probatio.Invalid, AttributeError, TypeError) as err:
        _LOGGER.debug(
            "The configuration does not load, looking up %s: %s", subject, err
        )
        return None
    return dict(conf)


def _themes_read_from(conf: dict[str, Any], config_dir: str, path: str) -> set[str]:
    target = os.path.realpath(os.path.join(config_dir, path))
    try:
        own = load_yaml(target, Secrets(Path(config_dir)))
    except _LOAD_ERRORS:
        own = None
    frontend = conf.get(FRONTEND_DOMAIN)
    themes = frontend.get(CONF_THEMES) if isinstance(frontend, dict) else None
    if not isinstance(own, dict) or not isinstance(themes, dict):
        return set()
    return {
        str(name)
        for name, value in themes.items()
        if name in own and _kept(own[name], value) and _from(target, name, value)
    }


def _kept(own: Any, merged: Any) -> bool:
    """Whether Core kept every leaf of ``own`` in ``merged``: a merged folder's
    later file replaces a theme whole, a package sets only leaves not yet set."""
    if isinstance(own, dict):
        return isinstance(merged, dict) and all(
            key in merged and _kept(value, merged[key]) for key, value in own.items()
        )
    return bool(own == merged)


def _from(target: str, *nodes: Any) -> bool:
    """Whether Core loaded any of ``nodes``, or a key or value in them, from
    ``target``."""
    return any(
        _file_of(node) == target
        or (isinstance(node, dict) and _from(target, *node.keys(), *node.values()))
        for node in nodes
    )


def _file_of(node: Any) -> str:
    return os.path.realpath(getattr(node, "__config_file__", ""))


def _empty(path: str) -> bool:
    """Whether ``path`` is a file holding no keys: one that loads as null
    (blank, comments only) or as an empty mapping (what removing a file's last
    key leaves)."""
    try:
        with open(path, encoding="utf-8") as handle:
            return yaml.safe_load(handle) in (None, {})
    except OSError, yaml.YAMLError:
        return False


def _packages(conf: dict[str, Any]) -> dict[str, Any]:
    """The packages ``homeassistant: packages:`` declares, as written, or {}."""
    core = conf.get(HOMEASSISTANT_DOMAIN)
    packages = core.get(CONF_PACKAGES) if isinstance(core, dict) else None
    return packages if isinstance(packages, dict) else {}


def _definitions(conf: dict[str, Any]) -> Iterator[tuple[str, str, Any]]:
    """Every (domain, key, body) in the configuration and its packages, each
    package walked as written."""
    for source in [conf, *_packages(conf).values()]:
        if not isinstance(source, dict):
            continue
        for domain in _DOMAINS:
            for section_key in extract_domain_configs(source, domain):
                section = source[section_key]
                if domain == "script":
                    if isinstance(section, dict):
                        for key, body in section.items():
                            yield domain, str(key), body
                    continue
                for body in section if isinstance(section, list) else [section]:
                    if isinstance(body, dict) and CONF_ID in body:
                        yield domain, str(body[CONF_ID]), body


def _files(body: Any) -> Iterator[str]:
    """The files named on a definition and everything nested in it.

    ``!include`` names the included value after the including file and
    ``!include_dir_merge_list`` keeps only each file's items, so such a file
    shows only through the strings, string keys, mappings and lists inside it.
    """
    stack = [body]
    while stack:
        node = stack.pop()
        if (name := getattr(node, "__config_file__", None)) is not None:
            yield name
        if isinstance(node, dict):
            stack.extend(node)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="config_file_items",
        schema={
            vol.Required("paths"): [str],
        },
        handler=_load,
    ),
)
