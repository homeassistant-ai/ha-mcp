"""What Home Assistant itself says about a YAML edit before it is written."""

from __future__ import annotations

from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any

import probatio
from annotatedyaml import Secrets
from annotatedyaml.loader import _is_file_valid, parse_yaml
from homeassistant.components.frontend import DATA_PANELS
from homeassistant.config import (
    ConfigErrorTranslationKey,
    ConfigExceptionInfo,
    async_process_component_config,
    extract_platform_integrations,
    format_homeassistant_error,
    format_schema_error,
)
from homeassistant.core import HomeAssistant, valid_domain
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.loader import IntegrationNotFound
from homeassistant.requirements import async_get_integration_with_requirements

from .config_file_items import _LOAD_ERRORS
from .websocket_api.flow_domains import _flow_helper_domains


def dashboard_url_taken(hass: HomeAssistant, url_path: str) -> str | None:
    """Why Home Assistant would not register a YAML dashboard on ``url_path``,
    or None.

    Core registers one panel per url_path at start-up. ``lovelace`` is exempt:
    a YAML dashboard there replaces the default dashboard. A YAML-mode panel
    there is the entry being edited. Without the frontend nothing serves a
    panel.
    """
    if url_path == "lovelace":
        return None
    panel = hass.data.get(DATA_PANELS, {}).get(url_path)
    if panel is None:
        return None
    mode = (panel.config or {}).get("mode")
    if mode == "yaml":
        return None
    if mode == "storage":
        return (
            f"A storage-mode dashboard already owns url_path '{url_path}'. Delete "
            f"it via ha_config_delete_dashboard(url_path='{url_path}') or pick a "
            "different url_path before registering a YAML-mode dashboard."
        )
    return (
        f"Home Assistant already serves the {panel.component_name} panel "
        f"'{url_path}'; pick a different url_path."
    )


def unread_package_file(
    normalized: str, package_dirs: set[str], named_dirs: set[str]
) -> str | None:
    """Why Home Assistant would not load the file ``normalized`` in a bound
    package folder, or None.

    Core's loader skips the files and folders its ``_is_file_valid`` refuses. A
    folder bound with ``!include_dir_named`` names each package after its
    file, and Core drops a package whose name ``cv.slug`` refuses.
    """
    path = PurePosixPath(normalized)
    folder = max(
        (d for d in package_dirs if path.is_relative_to(d)), key=len, default=None
    )
    if folder is None:
        return None
    skipped = [p for p in path.relative_to(folder).parts if not _is_file_valid(p)]
    if skipped:
        return (
            f"File '{normalized}' would not be loaded: Home Assistant's YAML "
            f"loader skips '{skipped[0]}'."
        )
    if folder in named_dirs:
        try:
            cv.slug(path.stem)
        except probatio.Invalid as err:
            return (
                f"File '{normalized}' would not be loaded: Home Assistant names "
                f"the package after the file and refuses the name ({err})."
            )
    return None


def config_domain(key: str) -> str:
    """The domain Core reads a top-level key as: ``sensor 2`` is ``sensor``."""
    try:
        return str(cv.domain_key(key))
    except probatio.Invalid:
        return key


def content_platforms(top_key: str, content: Any) -> list[str]:
    """The platforms Core's ``extract_platform_integrations`` reads from
    ``content`` under ``top_key``, in name order, without one that cannot name
    an integration (Core's loader raises ``ValueError`` for one with a dot)."""
    try:
        domain = cv.domain_key(top_key)
    except probatio.Invalid:  # Core skips such a key too
        return []
    found = extract_platform_integrations({top_key: content}, {domain})
    return sorted(p for p in found.get(domain, ()) if valid_domain(p))


async def helper_equivalent(
    hass: HomeAssistant,
    kind: str,
    action: str,
    path_parts: tuple[str, ...],
    content: Any,
) -> dict[str, str]:
    """The helper flow Home Assistant offers for what this edit adds, as
    ``{"helper_equivalent": <domain>}``, or an empty dict.

    The helper flows (Core's and those of installed custom integrations)
    cover a top-level key such as ``utility_meter`` and platforms such as
    ``statistics``, written under ``sensor:`` or ``binary_sensor:``; an
    entry under any key is matched by its ``platform``.
    """
    if kind != "single" or action not in ("add", "replace"):
        return {}
    flows = (await _flow_helper_domains(hass))["flow_domains"]
    if (domain := config_domain(path_parts[0])) in flows:
        return {"helper_equivalent": domain}
    for platform in content_platforms(path_parts[0], content):
        if platform in flows:
            return {"helper_equivalent": platform}
    return {}


def _load_as_core(config_dir: Path, target: Path, content: str) -> Any:
    """``content`` as Core's loader reads it from ``target``: includes resolve
    beside the file and ``!secret`` from the secrets.yaml files up to
    ``config_dir``."""
    stream = StringIO(content)
    stream.name = str(target)
    return parse_yaml(stream, Secrets(config_dir))


async def core_refusal(
    hass: HomeAssistant,
    kind: str,
    action: str,
    top_key: str,
    target: Path,
    new_content: str,
) -> str | None:
    """Why Home Assistant would refuse the edited key's configuration, or None.

    Runs the integration's own validation (``async_process_component_config``:
    its config validator, ``CONFIG_SCHEMA`` or platform schemas) on the key's
    whole value as the file will hold it, so an entry already in the file that
    Core refuses is reported as well. A validation error refuses, and so does
    a ``ValueError`` or ``TypeError`` validation lets through, since Core's
    own config check fails on it as well: Core's loader raises one for a
    platform name with a dot (``Invalid domain template.sensor``) or a
    platform that is a number or a boolean. Content Core's loader cannot read
    yet (a missing ``!secret`` or include), an integration or platform that is
    not installed, does not import or whose requirements cannot be installed,
    and a validator that crashes are left to the post-write check. Like Core's
    own check, this installs an integration's missing requirements. Some
    validators answer an invalid entry without an error: automation and script
    disable it (reported in ``config_check_invalid_items``), template logs it
    and skips it (reported in the reload's ``reload_log``); such an entry is
    written.
    """
    if kind not in ("single", "lovelace_dashboard") or action == "remove":
        return None
    try:
        loaded = await hass.async_add_executor_job(
            _load_as_core, Path(hass.config.config_dir), target, new_content
        )
        integration = await async_get_integration_with_requirements(
            hass, cv.domain_key(top_key)
        )
    # RequirementsNotFound is a HomeAssistantError, one of _LOAD_ERRORS.
    except (*_LOAD_ERRORS, IntegrationNotFound):
        return None
    conf = {top_key: loaded.get(top_key) or {}}
    try:
        info = await async_process_component_config(hass, conf, integration)
    except (ValueError, TypeError) as err:  # Core's check_config lets them through
        errors = [str(err)]
    else:
        errors = [
            message
            for item in info.exception_info_list
            if (message := _validation_error(hass, item))
        ]
    if not errors:
        return None
    return "Home Assistant refuses this configuration: " + "; ".join(errors)


_VALIDATION_ERRORS = {
    ConfigErrorTranslationKey.CONFIG_VALIDATION_ERR,
    ConfigErrorTranslationKey.PLATFORM_CONFIG_VALIDATION_ERR,
}


def _validation_error(hass: HomeAssistant, item: ConfigExceptionInfo) -> str | None:
    """A validation error worded as Core's check_config words it, or None for
    any other failure."""
    if item.translation_key not in _VALIDATION_ERRORS:
        return None
    exc = item.exception
    if isinstance(exc, probatio.Invalid):
        return format_schema_error(hass, exc, item.platform_path, item.config)
    if isinstance(exc, HomeAssistantError):
        return format_homeassistant_error(hass, exc, item.platform_path, item.config)
    return None
