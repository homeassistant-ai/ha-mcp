"""``ha_config_set_helper``'s name check fails open when its read drops.

Before a storage helper is created, the tool reads ``{type}/list`` to find a
helper with the same name. If that read loses its connection, the create goes
ahead (Home Assistant suffixes a duplicate name itself) and the skipped check
is logged and reported as skipped. A token Core refuses is no outage: the tool reports it at once
instead of logging in again for the create. Core and its WebSocket API are
real; only the socket drops or the token is revoked.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ha_mcp.tools.component_api import get_component_caps
from ha_mcp.tools.config_helpers.registry import NAME_CHECK_SKIPPED_WARNING
from ha_mcp.tools.core_refusals import failure_text, later_write_warning
from ha_mcp.tools.tools_config_helpers import HelperConfigTools

from .._command_faults import dropped_on, pooled_socket, registry_lookup_failing
from .._helper_tool_core import fresh_name, set_up
from .._receipt_faults import revoke
from .._tool_errors import error_of


async def test_a_dropped_name_check_still_creates_the_helper(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await set_up(hass, "input_boolean")
    name = fresh_name()
    socket = await pooled_socket(core_client)

    with (
        dropped_on(hass, "input_boolean/list", socket),
        caplog.at_level(logging.WARNING),
    ):
        result = await HelperConfigTools(core_client).ha_config_set_helper(
            helper_type="input_boolean", name=name
        )

    assert result["success"] is True
    assert result["action"] == "create"
    assert NAME_CHECK_SKIPPED_WARNING in result["warnings"]
    assert any(
        "input_boolean/list failed; skipped the name check" in r.getMessage()
        for r in caplog.records
    )
    listed = await core_client.run_ws_command({"type": "input_boolean/list"})
    assert name in {item["name"] for item in listed}


@pytest.mark.parametrize(
    ("helper_type", "config", "read"),
    [
        ("input_boolean", {}, "input_boolean/list"),
        (
            "min_max",
            {"entity_ids": ["sensor.a", "sensor.b"], "type": "mean"},
            "config_entries/get",
        ),
    ],
)
async def test_a_name_check_core_refuses_is_reported_not_read_as_no_duplicate(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    helper_type: str,
    config: dict[str, Any],
    read: str,
) -> None:
    await set_up(hass, "input_boolean")
    # Asked before, as in a running server: it reads the config entries too.
    assert await get_component_caps(core_client) is None

    with registry_lookup_failing(hass, read):
        with pytest.raises(HomeAssistantCommandError) as refused:
            await core_client.run_ws_command({"type": read})
        result = await HelperConfigTools(core_client).ha_config_set_helper(
            helper_type=helper_type, name=fresh_name(), config=config
        )

    assert result["action"] == "create"
    [warning] = [w for w in result["warnings"] if "one with this name" in w]
    assert failure_text(refused.value) in warning


@pytest.mark.parametrize("update", [False, True], ids=["create", "update"])
async def test_registry_fields_lost_after_the_helper_is_saved_are_a_warning(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
    update: bool,
) -> None:
    """The helper exists: an error would have the caller create it again."""
    await set_up(hass, "input_boolean")
    area = area_registry.async_create("Kitchen").id
    tools = HelperConfigTools(core_client)
    name = fresh_name()
    target: dict[str, Any] = {}
    if update:
        created = await tools.ha_config_set_helper(
            helper_type="input_boolean", name=name
        )
        target = {"helper_id": created["entity_id"]}
    socket = await pooled_socket(core_client)

    with dropped_on(hass, "config/entity_registry/update", socket):
        result = await tools.ha_config_set_helper(
            helper_type="input_boolean", name=name, area_id=area, **target
        )

    assert result["action"] == ("update" if update else "create")
    assert any("may have been applied" in w for w in result["warnings"])
    listed = await core_client.run_ws_command({"type": "input_boolean/list"})
    assert [item["name"] for item in listed] == [name]


@pytest.mark.parametrize(
    ("lost", "outcome"),
    [
        (HomeAssistantCommandNotSent("no connection"), "failed"),
        (HomeAssistantConnectionError("closed"), "may have been applied"),
    ],
    ids=["never-sent", "sent"],
)
def test_only_a_write_that_was_sent_may_have_been_applied(
    lost: Exception, outcome: str
) -> None:
    assert outcome in later_write_warning("Helper created", "registry update", lost)


# Revoking the token closes the server socket, leaving its heartbeat timer.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_refused_token_stops_the_create_at_the_name_check(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_access_token: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await set_up(hass, "input_boolean")
    revoke(hass, hass_access_token)

    with caplog.at_level(logging.WARNING), pytest.raises(ToolError) as exc:
        await HelperConfigTools(core_client).ha_config_set_helper(
            helper_type="input_boolean", name=fresh_name()
        )

    assert error_of(exc)["code"] == "AUTH_INVALID_TOKEN"
    assert not any("skipped the name check" in r.getMessage() for r in caplog.records)
