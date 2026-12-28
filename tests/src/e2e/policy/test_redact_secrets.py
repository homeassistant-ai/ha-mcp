"""Real e2e tests for the redact_secrets toggle (issue 2157).

Boots a fresh in-process ha-mcp server with ``REDACT_SECRETS=true`` against
the testcontainer HA (function-scoped — the session-scoped ``mcp_client``
boots without the flag) and verifies the deployable contract:

- reads keep working with the flag on: option values that no password field
  holds come back as stored, and a value only a running options flow could
  name is withheld;
- a config-entry flow write carrying a redaction sentinel is rejected with
  a structured validation error — with the flag ON and with it OFF (the
  round-trip guard is deliberately unconditional).

- a stored integration secret stays out of the options form: Core's
  own ``mjpeg`` options form marks its password secret, so a change in how
  Core serializes that marker fails here (#3002).

Add-on ``format: password`` options need a Supervisor add-on, which the test
container does not ship; that transformation is covered by the unit suite
(``tests/src/unit/redaction/test_redaction.py``).

Requires Docker (testcontainers); runs in CI.
"""

from __future__ import annotations

import json
import uuid

import pytest
from test_constants import TEST_TOKEN

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import REDACTED_SET, clear_known_secret_values, is_sentinel
from ha_mcp.server import HomeAssistantSmartMCPServer
from ha_mcp.utils.data_paths import get_data_dir

from ..utilities.assertions import MCPAssertions, safe_call_tool
from ..utilities.topology import component_surface_available


async def _build_redacting_server(container_info, monkeypatch, tmp_path):
    if container_info.get("backend") == "haos_inaddon":
        pytest.skip(
            "Inaddon backend uses the addon's own MCP endpoint; this test "
            "needs an in-process server with REDACT_SECRETS=true."
        )

    monkeypatch.setenv("REDACT_SECRETS", "true")
    monkeypatch.setenv("HA_MCP_CONFIG_DIR", str(tmp_path))
    get_data_dir.cache_clear()

    # Reset cached settings so the new server picks up the env vars.
    import ha_mcp.config

    monkeypatch.setattr(ha_mcp.config, "_settings", None)

    base_url = container_info["base_url"]
    token = container_info.get("token", TEST_TOKEN)
    ha_client = HomeAssistantClient(base_url=base_url, token=token)
    server = HomeAssistantSmartMCPServer(client=ha_client)
    return server, ha_client


@pytest.fixture
async def redacting_mcp(ha_container_with_fresh_config, monkeypatch, tmp_path):
    """In-process server with REDACT_SECRETS=true."""
    server, ha_client = await _build_redacting_server(
        ha_container_with_fresh_config, monkeypatch, tmp_path
    )
    client = Client(server.mcp)
    async with client:
        yield client, server
    await ha_client.close()
    get_data_dir.cache_clear()


async def _assert_options(client, entry_id, stored) -> dict | None:
    """The read returns ``stored``, or says that only the component reads it.
    Returns all options read."""
    async with MCPAssertions(client) as mcp:
        body = await mcp.call_tool_success("ha_get_integration", {"entry_id": entry_id})
    warnings = body.get("warnings") or []
    if component_surface_available():
        assert body["entry"]["options"].items() >= stored.items(), body
        assert not any("redact_secrets" in w for w in warnings), body
    else:
        assert "options" not in body["entry"], body
        assert any("ha_mcp_tools" in w for w in warnings), body
    return body["entry"].get("options")


@pytest.mark.asyncio
@pytest.mark.component_topology
async def test_options_of_an_entry_without_an_options_flow_are_not_redacted(
    redacting_mcp,
):
    """The seeded filesize entry stores an option though filesize has no options
    flow and no password field."""
    client, _server = redacting_mcp
    async with MCPAssertions(client) as mcp:
        listed = await mcp.call_tool_success(
            "ha_get_integration", {"domain": "filesize"}
        )
    [entry] = listed["entries"]
    assert entry["supports_options"] is False
    await _assert_options(
        client, entry["entry_id"], {"seeded": "stored without an options flow"}
    )


@pytest.mark.asyncio
@pytest.mark.component_topology
async def test_options_whose_forms_mark_no_password_are_shown(redacting_mcp):
    """Core's tod declares its forms, so a read knows that none of its fields is
    a password without starting the options flow."""
    client, _server = redacting_mcp
    times = {"after_time": "08:00:00", "before_time": "17:00:00"}
    async with MCPAssertions(client) as mcp:
        created = await mcp.call_tool_success(
            "ha_config_set_helper",
            {
                "helper_type": "tod",
                "name": "redact e2e tod",
                "config": {"name": "redact e2e tod", **times},
            },
        )
    entry_id = created["entry_id"]
    try:
        options = await _assert_options(client, entry_id, {"name": "redact e2e tod"})
        # Core 2027.1 stores each time inside its boundary's mapping: pass
        # that layout once 2027.1 is released.
        if options is not None:
            assert all(time in json.dumps(options) for time in times.values()), options
    finally:
        await safe_call_tool(
            client,
            "ha_remove_helpers_integrations",
            {"target": entry_id, "confirm": True},
        )


@pytest.mark.asyncio
@pytest.mark.component_topology
async def test_stored_integration_secret_stays_out_of_options_form_reads(
    redacting_mcp,
):
    """An agent opening an integration's options form must not get the stored
    password back. Core marks the field secret in its own serialization (since
    2026.11 a ``secret`` flag on a plain string field), so this fails when
    Core changes that marker and ha-mcp no longer recognises it (#3002)."""
    client, _server = redacting_mcp
    password = uuid.uuid4().hex
    async with MCPAssertions(client) as mcp:
        # Core's mjpeg flow stores the password in the entry and pre-fills its
        # options form with it, marked by nothing but Secret. Its URL check
        # runs against Home Assistant itself; the query keeps the URL unique.
        step = await mcp.call_tool_success("ha_set_integration", {"domain": "mjpeg"})
        entry_id = None
        flow_id = step["flow_id"]
        try:
            config = {
                "mjpeg_url": f"http://127.0.0.1:8123/manifest.json?{password[:8]}",
                "username": "redact-e2e",
                "password": password,
                "verify_ssl": False,
            }
            created = await mcp.call_tool_success(
                "ha_set_integration",
                {"domain": "mjpeg", "flow_id": flow_id, "config": config},
            )
            entry_id = created["entry_id"]
            flow_id = None
            # A server that never saw the value has nothing to scrub it with;
            # only recognising the field keeps it out.
            clear_known_secret_values()

            form = await mcp.call_tool_success(
                "ha_set_integration", {"entry_id": entry_id}
            )
            flow_id = form["flow_id"]
            assert password not in json.dumps(form), form
            step = form["step"]
            fields = step.get("fields", step.get("data_schema"))
            field = next(f for f in fields if f["name"] == "password")
            assert field["default"] == REDACTED_SET, field

            # The form read above recognised the field; start from nothing again.
            clear_known_secret_values()
            described = await mcp.call_tool_success(
                "ha_get_integration", {"entry_id": entry_id}
            )
            assert password not in json.dumps(described), described
            if component_surface_available():
                # mjpeg builds its options form while the flow runs.
                options = described["entry"]["options"]
                assert options and all(map(is_sentinel, options.values())), described
        finally:
            if flow_id:
                target = {"entry_id": entry_id} if entry_id else {"domain": "mjpeg"}
                await safe_call_tool(
                    client,
                    "ha_set_integration",
                    {**target, "flow_id": flow_id, "abort": True},
                )
            if entry_id:
                await safe_call_tool(
                    client,
                    "ha_remove_helpers_integrations",
                    {"target": entry_id, "confirm": True},
                )


async def _expect_sentinel_rejected(client: Client) -> None:
    """Create a flow helper with a sentinel-valued field; expect rejection."""
    body = await safe_call_tool(
        client,
        "ha_config_set_helper",
        {
            "helper_type": "group",
            "menu_choice": "light",
            "config": {
                "name": "redact e2e group",
                "entities": [REDACTED_SET],
            },
        },
    )
    error = body.get("error") or {}
    assert error.get("code") == "VALIDATION_INVALID_PARAMETER", body
    assert "placeholder" in error.get("message", ""), body


@pytest.mark.asyncio
async def test_sentinel_flow_write_rejected_with_flag_on(redacting_mcp):
    client, _server = redacting_mcp
    await _expect_sentinel_rejected(client)


@pytest.mark.asyncio
async def test_sentinel_flow_write_rejected_with_flag_off(mcp_client):
    """The round-trip guard is unconditional: the session server (flag off)
    must reject sentinel-valued flow writes too."""
    await _expect_sentinel_rejected(mcp_client)
