"""E2E coverage for config subentry create/list/delete.

The test uses Forecast.Solar because it is an in-tree HA integration with a
deterministic ``plane`` subentry flow. The entry's setup stops before it calls
the Forecast.Solar API (``utilities/forecast_solar.py``); a syntactically valid
fake API key is enough to allow multiple planes.
"""

from __future__ import annotations

from typing import Any

import pytest

from ...utilities.assertions import assert_mcp_success
from ...utilities.forecast_solar import forecast_solar_entry


def _find_forecast_plane(
    subentries: list[dict[str, Any]],
    *,
    modules_power: int,
) -> dict[str, Any] | None:
    """Return the Forecast.Solar plane subentry with the expected module power."""
    for subentry in subentries:
        if subentry.get("subentry_type") != "plane":
            continue
        data = subentry.get("data")
        if isinstance(data, dict) and data.get("modules_power") == modules_power:
            return subentry
        title = subentry.get("title")
        if isinstance(title, str) and f"{modules_power}W" in title:
            return subentry
    return None


@pytest.mark.asyncio
@pytest.mark.config
async def test_forecast_solar_config_subentry_create_list_delete(
    mcp_client: Any,
    ha_client: Any,
) -> None:
    """Create, list, and delete a Forecast.Solar plane config subentry."""
    modules_power = 1200

    async with forecast_solar_entry(ha_client, more_planes=True) as entry_id:
        # One form per call: the sources form (its defaults), then the plane.
        plane = {
            "helper_type": "config_subentry",
            "entry_id": entry_id,
            "subentry_type": "plane",
        }
        sources_raw = await mcp_client.call_tool(
            "ha_config_set_helper", {**plane, "config": {}}
        )
        plane_form = assert_mcp_success(sources_raw, "Answer the sources form")
        assert plane_form["step"]["step_id"] == "plane", plane_form
        create_raw = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                **plane,
                "flow_id": plane_form["flow_id"],
                "config": {
                    "declination": 35,
                    "azimuth": 190,
                    "modules_power": modules_power,
                },
            },
        )
        create_data = assert_mcp_success(create_raw, "Create forecast_solar plane")
        assert create_data.get("operation") == "created"

        list_raw = await mcp_client.call_tool(
            "ha_get_integration",
            {"entry_id": entry_id, "include_subentries": True},
        )
        list_data = assert_mcp_success(list_raw, "List forecast_solar subentries")
        subentries = list_data.get("subentries")
        assert isinstance(subentries, list), (
            f"Expected subentries list in response: {list_data}"
        )
        created = _find_forecast_plane(subentries, modules_power=modules_power)
        assert created is not None, (
            f"Created plane not found in subentries: {subentries}"
        )
        subentry_id = created.get("subentry_id")
        assert isinstance(subentry_id, str) and subentry_id, (
            f"Created subentry missing subentry_id: {created}"
        )

        delete_raw = await mcp_client.call_tool(
            "ha_remove_helpers_integrations",
            {
                "target": entry_id,
                "helper_type": "config_subentry",
                "subentry_id": subentry_id,
                "confirm": True,
            },
        )
        delete_data = assert_mcp_success(delete_raw, "Delete forecast_solar plane")
        assert delete_data.get("method") == "config_subentry_delete"

        after_raw = await mcp_client.call_tool(
            "ha_get_integration",
            {"entry_id": entry_id, "include_subentries": True},
        )
        after_data = assert_mcp_success(after_raw, "List subentries after delete")
        after_subentries = after_data.get("subentries")
        assert isinstance(after_subentries, list), (
            f"Expected subentries list after delete: {after_data}"
        )
        assert (
            _find_forecast_plane(after_subentries, modules_power=modules_power) is None
        )
