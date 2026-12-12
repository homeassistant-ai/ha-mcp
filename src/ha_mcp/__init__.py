"""
Home Assistant MCP Server

A Model Context Protocol server that provides complete control over Home Assistant
through REST API and WebSocket integration.
"""

import sys

if sys.version_info < (3, 14):
    # uvx and pip can be forced past requires-python. This runs before any
    # submodule is imported, so an older Python stops here instead of at a
    # SyntaxError in one; pyproject.toml keeps ruff on 3.13 syntax for this
    # file. stderr directly: logging is not set up yet.
    sys.stderr.write(
        f"ERROR: ha-mcp requires Python 3.14+, but you are running Python "
        f"{sys.version_info.major}.{sys.version_info.minor}.\n"
        "If using uvx, add '--python 3.14' to your config args:\n"
        '  "args": ["--python", "3.14", "--refresh", "ha-mcp@latest"]\n'
        "Or install Python 3.14: brew install python@3.14 (macOS) / "
        "sudo apt install python3.14 (Linux)\n"
    )
    sys.exit(1)

# Must be imported before anything that reaches fastmcp (``.auth`` below does),
# because fastmcp configures rich logging at import time and dies on a rich
# older than 13.9.4. Importing this module applies the shim. See #2186.
from . import rich_compat as rich_compat
from ._version import get_version

__version__ = get_version()
__author__ = "Julien"
__license__ = "MIT"

if __name__.endswith("._bundled.ha_mcp"):
    # .auth imports FastMCP. Let Core own logging from that first import.
    from custom_components.ha_mcp_tools.bundled_server import import_embedded_fastmcp

    import_embedded_fastmcp()

from .auth import HomeAssistantOAuthProvider
from .client.rest_client import HomeAssistantClient
from .config import Settings
from .errors import (
    ErrorCode,
    create_auth_error,
    create_config_error,
    create_connection_error,
    create_entity_not_found_error,
    create_entity_unavailable_after_dispatch_error,
    create_error_response,
    create_service_error,
    create_timeout_error,
    create_validation_error,
    get_error_code,
    get_error_message,
    is_error_response,
)
from .server import HomeAssistantSmartMCPServer

__all__ = [
    "Settings",
    "HomeAssistantClient",
    "HomeAssistantSmartMCPServer",
    "HomeAssistantOAuthProvider",
    # Error handling exports
    "ErrorCode",
    "create_error_response",
    "create_connection_error",
    "create_auth_error",
    "create_entity_not_found_error",
    "create_entity_unavailable_after_dispatch_error",
    "create_service_error",
    "create_validation_error",
    "create_config_error",
    "create_timeout_error",
    "is_error_response",
    "get_error_code",
    "get_error_message",
]
