"""What the server tells the user to do about the ``ha_mcp_tools`` component.

The embedded server ships inside the component, so there it never says to
install or update it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..config import is_embedded_mode
from ..errors import DEFAULT_SUGGESTIONS, ErrorCode

if TYPE_CHECKING:
    from .component_api import ComponentCaps

COMPONENT_VIA_MARKETPLACE = "via the Marketplace and restart Home Assistant."
WITHOUT_COMPONENT_DATA = "Without data from ha_mcp_tools"
# Said wherever a response is poorer for want of a component command.
COMPONENT_INSTALL_HINT = (
    f"Install the ha_mcp_tools component {COMPONENT_VIA_MARKETPLACE}"
)


def install_hint_if_absent(client: Any) -> str:
    """Append installation advice only on a confirmed no-component route."""
    from .component_api import component_absent

    return f" {COMPONENT_INSTALL_HINT}" if component_absent(client) else ""


def rest_last_reported_warning(client: Any) -> str:
    """Explain REST's timestamp limitation even when discovery succeeded."""
    return (
        "last_reported comes from Home Assistant's REST API, which can keep an "
        "older time while an entity reports an unchanged state "
        "(home-assistant/core#181392); the ha_mcp_tools component serves the live "
        f"value.{install_hint_if_absent(client)}"
    )


def failed_component_remedies() -> list[str]:
    """A missing capability is the only reason to recommend an update."""
    return list(DEFAULT_SUGGESTIONS[ErrorCode.COMPONENT_COMMAND_FAILED])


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
    """Describe the limitation. A skipped command says nothing about its health."""
    if caps is None:
        return (
            f"No ha_mcp_tools component answered, so {without}. If it is "
            f"installed, enable its entry; if not, install it {COMPONENT_VIA_MARKETPLACE}"
        )
    warning = f"{WITHOUT_COMPONENT_DATA}, {without}."
    if caps.missing and not is_embedded_mode():
        return f"{warning} Update it {COMPONENT_VIA_MARKETPLACE}"
    return warning


def component_unasked_warning(reason: Exception | str, without: str) -> str:
    """A read that could not ask the component whether it serves its part."""
    return f"The ha_mcp_tools component could not be asked ({reason}), so {without}."
