"""Dashboard resources Home Assistant reads from ``configuration.yaml``."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_resources import ResourceTools

from ._tool_errors import rejected_call_body


@pytest.fixture
async def yaml_mode(hass: HomeAssistant) -> None:
    resources = [{"url": "/local/card.js", "type": "module"}]
    assert await async_setup_component(
        hass,
        "lovelace",
        {"lovelace": {"resource_mode": "yaml", "resources": resources}},
    )


@pytest.mark.usefixtures("yaml_mode")
async def test_a_patch_finds_no_resource_by_id_among_rows_without_one(
    core_client: HomeAssistantClient,
) -> None:
    rows = await core_client.run_ws_command({"type": "lovelace/resources"})
    assert rows and "id" not in rows[0]

    body = await rejected_call_body(
        ResourceTools(core_client).ha_config_set_dashboard_resource(
            resource_id="abc", edits=[{"old": "a", "new": "b"}]
        )
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
