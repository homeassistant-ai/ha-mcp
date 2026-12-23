"""An update's blank name goes to Core, which judges it (#2632)."""

from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools

from .._helper_tool_core import create_item, set_up, stored_item


async def test_a_blank_helper_name_is_stored_as_cores_schema_takes_it(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's input_boolean schema takes any string that is not empty as a
    name; the tool must not refuse one on Core's behalf."""
    await set_up(hass, "input_boolean")
    item_id = await create_item(core_client, "input_boolean", {})

    await HelperConfigTools(core_client).ha_config_set_helper(
        helper_type="input_boolean",
        helper_id=item_id,
        config={"name": "  "},
        wait=False,
    )

    stored = await stored_item(core_client, "input_boolean", item_id)
    assert stored["name"] == "  "
