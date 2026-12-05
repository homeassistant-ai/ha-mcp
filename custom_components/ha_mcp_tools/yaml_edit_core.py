"""What Home Assistant itself says about a YAML edit before it is written."""

from __future__ import annotations

from homeassistant.components.frontend import DATA_PANELS
from homeassistant.core import HomeAssistant


def dashboard_url_path_taken(hass: HomeAssistant, url_path: str) -> str | None:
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
