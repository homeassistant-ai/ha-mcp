"""
Home Assistant HTTP client with authentication and error handling.
"""

from .exceptions import (
    HomeAssistantAdminRequiredError as HomeAssistantAdminRequiredError,
)
from .exceptions import (
    HomeAssistantAPIError as HomeAssistantAPIError,
)
from .exceptions import (
    HomeAssistantAuthError as HomeAssistantAuthError,
)
from .exceptions import (
    HomeAssistantCommandError as HomeAssistantCommandError,
)
from .exceptions import (
    HomeAssistantCommandNotSent as HomeAssistantCommandNotSent,
)
from .exceptions import (
    HomeAssistantCommandTimeout as HomeAssistantCommandTimeout,
)
from .exceptions import (
    HomeAssistantConnectionError as HomeAssistantConnectionError,
)
from .exceptions import (
    HomeAssistantError as HomeAssistantError,
)
from .rest.automations import AutomationsMixin
from .rest.config_entries import ConfigEntriesMixin
from .rest.logs import LogsMixin
from .rest.scenes import ScenesMixin
from .rest.scripts import ScriptsMixin
from .rest.services import ServicesMixin

# The exceptions other modules import from here.
__all__ = [
    "HomeAssistantAdminRequiredError",
    "HomeAssistantAPIError",
    "HomeAssistantAuthError",
    "HomeAssistantClient",
    "HomeAssistantCommandError",
    "HomeAssistantCommandNotSent",
    "HomeAssistantCommandTimeout",
    "HomeAssistantConnectionError",
    "HomeAssistantError",
]


class HomeAssistantClient(
    ServicesMixin,
    LogsMixin,
    AutomationsMixin,
    ConfigEntriesMixin,
    ScriptsMixin,
    ScenesMixin,
):
    """Authenticated HTTP client for Home Assistant API."""
