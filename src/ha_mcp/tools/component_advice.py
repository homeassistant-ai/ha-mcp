"""What the server tells the user to do about the ``ha_mcp_tools`` component.

The embedded server ships inside the component, so there it never says to
install or update it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..config import is_embedded_mode
from ..errors import DEFAULT_SUGGESTIONS, ErrorCode

if TYPE_CHECKING:
    from .component_api import ComponentCaps

COMPONENT_VIA_MARKETPLACE = "via the Marketplace and restart Home Assistant."
# Said wherever a response is poorer for want of a component command.
COMPONENT_INSTALL_HINT = (
    f"Install or update the ha_mcp_tools component {COMPONENT_VIA_MARKETPLACE}"
)


# Said where a state's last_reported comes from REST rather than the component.
REST_LAST_REPORTED_WARNING = (
    "last_reported comes from Home Assistant's REST API, which can keep an "
    "older time while an entity reports an unchanged state "
    "(home-assistant/core#181392); the ha_mcp_tools component serves the live "
    f"value. {COMPONENT_INSTALL_HINT}"
)


def failed_handshake_fix() -> str:
    """How to repair a component whose handshake fails; nothing known in the
    embedded server, which ships inside it."""
    if is_embedded_mode():
        return ""
    return (
        "Update the ha_mcp_tools component via the Marketplace, or reload its "
        "HA-MCP Server entry, and restart Home Assistant."
    )


def failed_component_remedies() -> list[str]:
    """What to suggest when an installed component failed. The embedded server
    ships inside the component, so it is never older than the server there."""
    reported = DEFAULT_SUGGESTIONS[ErrorCode.COMPONENT_COMMAND_FAILED]
    if is_embedded_mode():
        return list(reported)
    return [
        "Update the ha_mcp_tools component if it is older than this server",
        *reported,
    ]


def failed_bridge_hint() -> str:
    """The remedy a failed component bridge states in its message, which
    callers quote as a warning."""
    if is_embedded_mode():
        return " ".join(failed_component_remedies()) + "."
    return COMPONENT_INSTALL_HINT


def install_the_integration_step() -> list[str]:
    """The step that installs the HA-MCP integration when it is missing; none
    in the embedded server, which the installed integration runs."""
    if is_embedded_mode():
        return []
    return [
        "If the HA-MCP integration is not listed there, install it "
        + "from the default catalog: ha_manage_hacs("
        + 'action="download", '
        + 'repository_id="homeassistant-ai/ha-mcp"), '
        + "then restart Home Assistant (ha_restart)",
    ]


def component_unusable_warning(caps: ComponentCaps | None, without: str) -> str:
    """Why a read came without the component's part, and how to get it.

    ``caps`` is None when no component answered (enable or install it);
    otherwise the component is outdated or failed its command, and
    ``legacy_component_fallback`` sent the read on without it (update it), or,
    in the embedded server, which ships inside the component, it failed
    (report it).
    """
    if caps is None:
        return (
            f"No ha_mcp_tools component answered, so {without}. If it is "
            f"installed, enable its entry; if not, install it {COMPONENT_VIA_MARKETPLACE}"
        )
    if is_embedded_mode():
        remedies = " ".join(failed_component_remedies())
        return (
            f"The ha_mcp_tools component failed its command, so {without}. {remedies}."
        )
    return (
        f"The ha_mcp_tools component is outdated or failed its command, so "
        f"{without}. Update it {COMPONENT_VIA_MARKETPLACE}"
    )


def component_unasked_warning(exc: Exception, without: str) -> str:
    """A read that could not ask the component whether it serves its part."""
    return f"The ha_mcp_tools component could not be asked ({exc}), so {without}."
