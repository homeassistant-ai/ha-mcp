"""Home Assistant's backup encryption key stays on the server while redact_secrets is on (#3298).

The key decrypts every backup. ``backup/config/info`` returns it, and an agent
sends that command through any raw WebSocket route: ha_call_service's
``ws_command``, the backup entry's ``ws_command`` and the Code Mode bridge. The
server is the real one, called over MCP as a client calls it; Core's backup
integration answers, with the key the user configured.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import REDACTED_SET

from .._backup_snapshot_core import BackupInstall
from .._backup_snapshot_core import backup_install as backup_install
from .._real_server import build_server
from .._redaction_registry import clean_registry as clean_registry

KEY = "AB12-CD34-EF56-GH78-IJ90-KL12-MN34"
ROUTES = ["ha_call_service", "entry_ws_command", "code_mode"]


@pytest.fixture
async def backup(hass: HomeAssistant, backup_install: BackupInstall) -> BackupInstall:
    """Core's backup integration, its automatic backups encrypted with ``KEY``."""
    assert await async_setup_component(hass, "config", {})
    await backup_install.core()
    # Core creates the backup config entry from a discovery flow it starts as a
    # background task, which a plain block_till_done does not wait for.
    await hass.async_block_till_done(wait_background_tasks=True)
    await backup_install.configure(password=KEY)
    return backup_install


def _call_for(
    hass: HomeAssistant, route: str, command: str, data: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """The tool and arguments that send ``command`` through ``route``."""
    if route == "ha_call_service":
        return "ha_call_service", {"ws_command": command, "data": data}
    if route == "entry_ws_command":
        (entry,) = hass.config_entries.async_entries("backup")
        return "ha_set_integration", {
            "entry_id": entry.entry_id,
            "ws_command": command,
            "ws_data": data,
        }
    code = f"await ws_send({ {'type': command, **data}!r})"
    return "ha_manage_custom_tool", {"code": code, "justification": "unit test"}


async def _send(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    command: str,
    data: dict[str, Any],
    *,
    redact: bool = True,
    refused: bool = False,
) -> tuple[str, Any]:
    """Send ``command`` over MCP: the text the client reads, and the structured content.

    The call must fail as an MCP error exactly when ``refused``.
    """
    monkeypatch.setenv("REDACT_SECRETS", "true" if redact else "false")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")
    monkeypatch.setenv("ENABLE_CODE_MODE", "true")
    tool, arguments = _call_for(hass, route, command, data)
    return await _run(core_client, monkeypatch, tool, arguments, refused=refused)


async def _run(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    *,
    refused: bool = False,
) -> tuple[str, Any]:
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    (block,) = result.content
    assert result.is_error is refused, block.text
    return block.text, result.structured_content


async def _code_mode(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch, code: str
) -> Any:
    """What ``code`` evaluates to in Code Mode, with redaction on."""
    monkeypatch.setenv("REDACT_SECRETS", "true")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")
    monkeypatch.setenv("ENABLE_CODE_MODE", "true")
    _, structured = await _run(
        core_client,
        monkeypatch,
        "ha_manage_custom_tool",
        {"code": code, "justification": "unit test"},
    )
    return structured["data"]["result"]


def _reply(route: str, structured: dict[str, Any]) -> Any:
    """Core's ``result`` where the route's tool puts it."""
    if route == "code_mode":
        return structured["data"]["result"]["result"]
    return structured["result"]


# Every route with redaction on, and one with it off: off is one passthrough
# for all of them.
CASES = [*((route, True) for route in ROUTES), ("ha_call_service", False)]


@pytest.mark.parametrize(("route", "redact"), CASES)
async def test_the_backup_key_is_shown_only_with_redaction_off(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    backup: BackupInstall,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    redact: bool,
) -> None:
    text, structured = await _send(
        hass, core_client, monkeypatch, route, "backup/config/info", {}, redact=redact
    )

    shown = REDACTED_SET if redact else KEY
    assert _reply(route, structured)["config"]["create_backup"]["password"] == shown
    assert (KEY in text) is not redact


@pytest.mark.parametrize(("route", "redact"), CASES)
async def test_a_redacted_backup_key_is_not_written_back(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    backup: BackupInstall,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    redact: bool,
) -> None:
    """Sending the read back to change the schedule would replace the key,
    also after redact_secrets is turned off again."""
    data = {"create_backup": {"password": REDACTED_SET}}

    text, _ = await _send(
        hass,
        core_client,
        monkeypatch,
        route,
        "backup/config/update",
        data,
        redact=redact,
        # The Code Mode bridge hands its refusal to the code as a result.
        refused=route != "code_mode",
    )

    assert "create_backup.password" in text
    stored = await backup.command("backup/config/info")
    assert stored["config"]["create_backup"]["password"] == KEY


async def test_an_update_that_leaves_the_key_out_applies_and_keeps_it(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    backup: BackupInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the refusal tells the caller to send instead."""
    await _send(
        hass,
        core_client,
        monkeypatch,
        "ha_call_service",
        "backup/config/update",
        {"create_backup": {"include_database": False}},
    )

    stored = (await backup.command("backup/config/info"))["config"]
    assert stored["create_backup"]["include_database"] is False
    assert stored["create_backup"]["password"] == KEY


async def test_code_mode_gets_the_key_already_redacted(
    core_client: HomeAssistantClient,
    backup: BackupInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its code can return the key alone, where no setting names it any more."""
    code = (
        'reply = await ws_send({"type": "backup/config/info"})\n'
        'reply["result"]["config"]["create_backup"]["password"]'
    )

    assert await _code_mode(core_client, monkeypatch, code) == REDACTED_SET


async def test_a_read_through_a_nested_tool_call_keeps_the_set_marker(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    backup: BackupInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The inner call's answer is redacted already; its marker is no secret to
    scrub from every later answer."""
    code = (
        'await call_tool("ha_call_service", '
        '{"ws_command": "backup/config/info", "data": {}})'
    )
    await _code_mode(core_client, monkeypatch, code)

    _, structured = await _send(
        hass, core_client, monkeypatch, "ha_call_service", "backup/config/info", {}
    )

    assert structured["result"]["config"]["create_backup"]["password"] == REDACTED_SET
