"""The category ``ha_manage_updates`` gives an update entity on an
installation without the component, where no entity class is read."""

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


@no_component_only
def categorize_update(
    platform: str | None, attributes: dict[str, Any]
) -> tuple[str, str | None]:
    """An update entity's category by its integration and Core's attributes,
    and which of Supervisor's updates it is (None for any other)."""
    if platform == "hassio":
        kind = _HASSIO_TITLES.get(attributes.get("title") or "", "addons")
        return kind, kind
    return _integration_category(platform, attributes), None
