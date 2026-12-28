"""What the server tells the user to do about the ``ha_mcp_tools`` component.

The embedded server ships inside the component, so there it never says to
install or update it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NoReturn

from ..config import is_embedded_mode
from ..errors import DEFAULT_SUGGESTIONS, ErrorCode, create_error_response

if TYPE_CHECKING:
    from .component_api import ComponentCaps

COMPONENT_VIA_MARKETPLACE = "via the Marketplace and restart Home Assistant."
WITHOUT_COMPONENT_DATA = "Without data from ha_mcp_tools"
# Said wherever a response is poorer because no component answered. Core sets
# up no integration whose entries are all disabled, so after a restart such an
# installed component does not answer either. An external server needs only
# the File & YAML Tools entry. One text with the error code's own suggestions.
COMPONENT_INSTALL_HINT = (
    ". ".join(DEFAULT_SUGGESTIONS[ErrorCode.COMPONENT_NOT_INSTALLED]) + "."
)


def install_hint_if_absent(client: Any) -> str:
    """Append installation advice only on a confirmed no-component route."""
    from .component_api import component_absent

    return f" {COMPONENT_INSTALL_HINT}" if component_absent(client) else ""


def component_remedy() -> str:
    """The no-component advice: enable or add the File & YAML Tools entry, or
    install the component. Nothing in the embedded server, which ships with
    its component."""
    if is_embedded_mode():
        return ""
    return COMPONENT_INSTALL_HINT


def rest_last_reported_warning(client: Any) -> str:
    """Explain REST's timestamp limitation even when discovery succeeded."""
    return (
        "last_reported comes from Home Assistant's REST API, which can keep an "
        "older time while an entity reports an unchanged state "
        "(home-assistant/core#181392); the ha_mcp_tools component serves the live "
        f"value.{install_hint_if_absent(client)}"
    )


def failed_component_remedies() -> list[str]:
    """Remedies for a component that failed; only an outdated one is told to update."""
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
        return f"No ha_mcp_tools component answered, so {without}. {COMPONENT_INSTALL_HINT}"
    warning = f"{WITHOUT_COMPONENT_DATA}, {without}."
    if caps.outdated and not is_embedded_mode():
        from .component_api import component_outdated_text

        return f"{warning} {component_outdated_text(caps.component_version)}"
    return warning


def raise_component_unusable(caps: ComponentCaps | None, without: str) -> NoReturn:
    """Refuse a read the component would serve. Where the message says what to
    do, the suggestions do not repeat it in other words."""
    from .helpers import raise_tool_error

    # The code follows what answered: no component, one of another version (the
    # advice is to update it), or one that served the command and failed.
    if caps is None:
        code = ErrorCode.COMPONENT_NOT_INSTALLED
    elif caps.outdated and not is_embedded_mode():
        code = ErrorCode.COMPONENT_OUTDATED
    else:
        code = ErrorCode.COMPONENT_COMMAND_FAILED
    raise_tool_error(
        create_error_response(
            code,
            component_unusable_warning(caps, without),
            suggestions=["Retry the call once the component answers"],
        )
    )


def component_unasked_warning(reason: Exception | str, without: str) -> str:
    """A read that could not ask the component whether it serves its part."""
    return f"The ha_mcp_tools component could not be asked ({reason}), so {without}."
