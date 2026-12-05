"""What Home Assistant itself says about a YAML edit before it is written."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

import voluptuous as vol
from homeassistant.components.frontend import DATA_PANELS
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv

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

    Core's loader skips every file and folder whose name starts with a dot. A
    folder bound with ``!include_dir_named`` names each package after its
    file, and Core drops a package whose name ``cv.slug`` refuses.
    """
    path = PurePosixPath(normalized)
    folder = max(
        (d for d in package_dirs if path.is_relative_to(d)), key=len, default=None
    )
    if folder is None:
        return None
    if any(part.startswith(".") for part in path.relative_to(folder).parts):
        return (
            f"File '{normalized}' would not be loaded: Home Assistant skips "
            "files and folders whose name starts with a dot."
        )
    if folder in named_dirs:
        try:
            cv.slug(path.stem)
        except vol.Invalid as err:
            return (
                f"File '{normalized}' would not be loaded: Home Assistant names "
                f"the package after the file and refuses the name ({err})."
            )
    return None


async def helper_equivalent(
    hass: HomeAssistant,
    kind: str,
    action: str,
    path_parts: tuple[str, ...],
    content: Any,
) -> dict[str, str]:
    """The helper flow Home Assistant offers for what this edit adds, as
    ``{"helper_equivalent": <domain>}``, or an empty dict.

    Core's helper flows cover a top-level key such as ``utility_meter`` and
    platforms written under ``sensor:`` or ``binary_sensor:`` such as
    ``statistics``; a platform entry is matched by its ``platform``.
    """
    if kind != "single" or action not in ("add", "replace"):
        return {}
    flows = (await _flow_helper_domains(hass))["flow_domains"]
    if path_parts[0] in flows:
        return {"helper_equivalent": path_parts[0]}
    for entry in content if isinstance(content, list) else [content]:
        if isinstance(entry, dict) and entry.get("platform") in flows:
            return {"helper_equivalent": entry["platform"]}
    return {}
