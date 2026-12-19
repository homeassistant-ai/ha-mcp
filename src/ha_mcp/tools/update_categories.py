"""The category ``ha_manage_updates`` files an update entity under."""

from typing import Any

from .no_component import no_component_only

# The integration whose update entities are store repositories.
_STORE_PLATFORM = "marketplace"
# Without the component no entity class is read: the hassio platform names its
# system update entities with these fixed titles and every other entity it adds
# is an app; the frontend's getUpdateType tells them apart by the same test.
_HASSIO_TITLES = {
    "Home Assistant Core": "core",
    "Home Assistant Operating System": "os",
    "Home Assistant Supervisor": "supervisor",
}


def _integration_category(platform: str | None, attributes: dict[str, Any]) -> str:
    if platform == _STORE_PLATFORM:
        return "hacs"
    if attributes.get("device_class") == "firmware":
        return "devices"
    return "other"


def bridge_category(
    platform: str | None, attributes: dict[str, Any], hassio_kind: str | None
) -> str:
    """A component row's category: a Supervisor update's kind as the component
    read it from Core's own hassio entity class, else by its integration and
    Core's attributes."""
    return hassio_kind or _integration_category(platform, attributes)


@no_component_only
def categorize_update(platform: str | None, attributes: dict[str, Any]) -> str:
    """Categorize an update entity by its integration and Core's attributes."""
    if platform == "hassio":
        return _HASSIO_TITLES.get(attributes.get("title") or "", "addons")
    return _integration_category(platform, attributes)
