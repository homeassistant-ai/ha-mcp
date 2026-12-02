"""Home Assistant's version against the minimum this ha-mcp release needs.

The component and the app refuse a Home Assistant below it. A Docker, pip or
stdio server cannot, so it warns at startup and in ``ha_get_overview`` and
``ha_get_system_health``.
"""

import logging
from typing import Any

from packaging.version import InvalidVersion, Version

from .client.exceptions import HomeAssistantError

logger = logging.getLogger(__name__)

# Level with hacs.json (test_component_metadata.py): b0 lets the betas in.
MIN_HOME_ASSISTANT_VERSION = "2026.12.0b0"
_REQUIRED = "2026.12"


def core_floor_warning(version: Any) -> str | None:
    """The warning for a Home Assistant ``version`` below the minimum, else None."""
    try:
        if Version(str(version)) >= Version(MIN_HOME_ASSISTANT_VERSION):
            return None
    except InvalidVersion:
        return None
    return (
        f"Home Assistant {version} is older than {_REQUIRED}, which this ha-mcp "
        "release requires: some tools fail, or skip checks Home Assistant "
        f"{_REQUIRED} makes itself. Update Home Assistant to {_REQUIRED} or newer."
    )


async def core_floor_warning_for(client: Any) -> str | None:
    """``core_floor_warning`` for the Home Assistant ``client`` reaches; None
    when its version cannot be read."""
    try:
        config = await client.get_config()
    except HomeAssistantError:
        logger.debug("Home Assistant's version could not be read", exc_info=True)
        return None
    return core_floor_warning(config.get("version"))
