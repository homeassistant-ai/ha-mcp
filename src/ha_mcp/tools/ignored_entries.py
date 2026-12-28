"""Ignored config entries (``source == "ignore"``) without the component.

Core never sets an ignored entry up, so its flows can raise (#2927), while
Core's ``supports_options`` and ``supports_reconfigure`` ask only the domain's
flow handler, never ``source``. The frontend lists ignored entries apart, with
only a stop-ignoring action. ``ha_get_integration`` returns Core's row as it is;
``ha_search`` opens no options flow of an ignored entry. Core's own flow tools
refuse to start either flow; its REST endpoints do not, so the REST flow route
refuses it here. A restore of options starts its flow over REST too, but only
where they changed since the snapshot, and nothing changes an ignored entry's.
"""

from typing import Any

from ..errors import ErrorCode, create_error_response
from .helpers import raise_tool_error
from .no_component import no_component_only


@no_component_only
def normalize_ignored_entry(entry: dict[str, Any]) -> None:
    """Report an ignored entry as having no options or reconfigure flow."""
    if entry.get("source") == "ignore":
        entry["supports_options"] = False
        entry["supports_reconfigure"] = False


@no_component_only
def refuse_ignored_entry(entry: dict[str, Any], *, action: str, entry_id: str) -> None:
    """Refuse ``action``, which starts a flow, on an ignored entry."""
    if entry.get("source") != "ignore":
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Cannot {action} config entry '{entry_id}': it is ignored, so "
            "Home Assistant never set it up, and ha-mcp starts no flow for it.",
            suggestions=[
                (
                    "Stop ignoring it in the Home Assistant UI (Settings > Devices "
                    "& services, ignored integrations), then set the integration up."
                )
            ],
            context={"entry_id": entry_id, "domain": entry.get("domain")},
        )
    )
