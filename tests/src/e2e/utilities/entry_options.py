"""Read a config entry's stored options in either lane topology."""

from typing import Any

from ha_mcp.tools.integration_schema import options_from_form_flow

from .assertions import MCPAssertions


async def stored_options(mcp: MCPAssertions, entry_id: str) -> dict[str, Any]:
    """The options the component serves, or, where no component is installed,
    the values the options form shows, which lists a section's fields at the
    top level. Only the second opens the options flow, and ends it."""
    entry = (await mcp.call_tool_success("ha_get_integration", {"entry_id": entry_id}))[
        "entry"
    ]
    if "options" in entry:
        options: dict[str, Any] = entry["options"]
        return options
    opened = await mcp.call_tool_success("ha_set_integration", {"entry_id": entry_id})
    await mcp.call_tool_success(
        "ha_set_integration",
        {"entry_id": entry_id, "flow_id": opened["flow_id"], "abort": True},
    )
    return options_from_form_flow(opened["step"])
