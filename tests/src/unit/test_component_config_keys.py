"""``ha_mcp_tools/config_keys``: an automation's or script's config keys, read from Core."""

from __future__ import annotations

from pytest_homeassistant.typing import MockHAClientWebSocket

from ._component_core import ws_call, ws_result


async def test_the_script_keys_are_cores_script_fields_and_its_blueprint_key(
    component_ws: MockHAClientWebSocket,
) -> None:
    keys = (await ws_result(component_ws, "ha_mcp_tools/config_keys", domain="script"))[
        "keys"
    ]

    assert {"sequence", "trace", "fields", "use_blueprint"} <= set(keys)
    assert "triggers" not in keys


async def test_the_automation_keys_are_cores_automation_fields_and_its_blueprint_key(
    component_ws: MockHAClientWebSocket,
) -> None:
    keys = (
        await ws_result(component_ws, "ha_mcp_tools/config_keys", domain="automation")
    )["keys"]

    assert {
        "id",
        "triggers",
        "actions",
        "trace",
        "initial_state",
        "trigger_variables",
        "use_blueprint",
    } <= set(keys)
    # The singular forms Core renames to the plural keys.
    assert {"trigger", "condition", "action"} <= set(keys)
    assert "sequence" not in keys


async def test_another_domain_is_refused(component_ws: MockHAClientWebSocket) -> None:
    reply = await ws_call(component_ws, "ha_mcp_tools/config_keys", domain="scene")

    assert reply["success"] is False
