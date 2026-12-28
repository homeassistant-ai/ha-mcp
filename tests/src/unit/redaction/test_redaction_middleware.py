"""Known secret values never leave the server in a tool's answer (#2157).

The server is the real one, built with ``REDACT_SECRETS`` set as an operator
sets it, and called over MCP as a client calls it. ``ha_get_state`` reads a
real ``hass`` through the server's own client; the secret is one the server
learned earlier (an app option or an options form it read). The options of an
app that Supervisor quotes on refusing them need no such read.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import (
    REDACTED_KNOWN,
    REDACTED_OPTIONS,
    register_known_secret_values,
)
from ha_mcp.utils.usage_logger import get_recent_logs

from .._real_server import build_server
from .._redaction_registry import clean_registry as clean_registry
from .._tools_addons_core import SLUG, Route, options_refusal
from .._tools_addons_core import core_route as core_route
from .._tools_addons_core import core_supervisor as core_supervisor
from .._tools_addons_core import supervisor as supervisor
from .._tools_addons_core import target_app as target_app

# As Core passes it on: without Supervisor's error key.
REASON = f"App {SLUG} has invalid options: Unknown secret 'pw'"
REFUSAL = options_refusal(
    {"customize": {"active": False}, "password": "q7w", "name": 'a "b"'}, REASON
)
# Supervisor's refusal of a setting that is no app option.
REFUSED_SETTING = "extra keys not allowed @ data['mqtt']. Got {'host': 'a'}"


async def _get_state(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    entity_id: str,
    *,
    redact: bool = True,
) -> tuple[str, Any]:
    """``ha_get_state`` over MCP: the text the client reads, and the
    structured content."""
    return await _call(
        core_client, monkeypatch, "ha_get_state", {"entity_id": entity_id}, redact
    )


async def _call(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    redact: bool,
) -> tuple[str, Any]:
    monkeypatch.setenv("REDACT_SECRETS", "true" if redact else "false")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    (block,) = result.content
    return block.text, result.structured_content


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_a_known_secret_in_a_state_is_shown_only_with_redaction_off(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    hass.states.async_set("sensor.vault", "on", {"token": "SECRETVALUE1", "ok": "x"})
    register_known_secret_values(["SECRETVALUE1"])

    text, structured = await _get_state(
        core_client, monkeypatch, "sensor.vault", redact=redact
    )

    shown = REDACTED_KNOWN if redact else "SECRETVALUE1"
    assert structured["data"]["attributes"] == {"token": shown, "ok": "x"}
    assert f'"attributes":{{"token":"{shown}","ok":"x"}}' in text


@pytest.mark.parametrize("secret", ["secretvalue1", "müller1234"])
@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_a_known_secret_in_a_tool_error_is_shown_only_with_redaction_off(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
    secret: str,
) -> None:
    """A tool error is JSON in which a letter such as ü is escaped."""
    register_known_secret_values([secret])

    text, _ = await _get_state(
        core_client, monkeypatch, f"sensor.{secret}", redact=redact
    )

    shown = REDACTED_KNOWN if redact else json.dumps(secret)[1:-1]
    assert f'"message": "Entity \'sensor.{shown}\' not found"' in text


@pytest.mark.parametrize("secret", ['pass"word\\x', 'Müller"1234'])
async def test_a_secret_with_quotes_is_scrubbed_from_the_json_text_too(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    secret: str,
) -> None:
    """The text block is the answer's JSON, where a quote or backslash in
    the secret is escaped and a letter such as ü is not."""
    hass.states.async_set("sensor.vault", "on", {"token": secret})
    register_known_secret_values([secret])

    text, structured = await _get_state(core_client, monkeypatch, "sensor.vault")

    assert structured["data"]["attributes"] == {"token": REDACTED_KNOWN}
    assert f'"attributes":{{"token":"{REDACTED_KNOWN}"}}' in text


async def test_a_secret_inside_a_longer_one_leaves_no_fragment_in_the_answer(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("sensor.vault", "on", {"token": "SECRET-xLONGER"})
    register_known_secret_values(["SECRET-x", "SECRET-xLONGER"])

    text, structured = await _get_state(core_client, monkeypatch, "sensor.vault")

    assert structured["data"]["attributes"] == {"token": REDACTED_KNOWN}
    assert f'"attributes":{{"token":"{REDACTED_KNOWN}"}}' in text


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_refused_app_options_in_an_answer_are_shown_only_with_redaction_off(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    # Supervisor quotes the name of a missing secret as saved.
    names = ["'pw'", "'pw\nold'", "'pw. Got old'"]
    refusals = [REFUSAL.replace("'pw'", name) for name in names]
    kept = [REFUSED_SETTING, f"{REASON}. Got {REDACTED_OPTIONS}\n{REFUSED_SETTING}"]
    hass.states.async_set("sensor.log", "on", {"lines": [*refusals, *kept]})

    text, structured = await _get_state(
        core_client, monkeypatch, "sensor.log", redact=redact
    )

    if redact:
        shown = f"{REASON}. Got {REDACTED_OPTIONS}"
        refusals = [shown.replace("'pw'", name) for name in names]
    lines = {"lines": [*refusals, *kept]}
    assert structured["data"]["attributes"] == lines
    assert json.loads(text)["data"]["attributes"] == lines


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_refused_app_options_in_a_tool_error_are_shown_only_with_redaction_off(
    core_route: Route, monkeypatch: pytest.MonkeyPatch, redact: bool
) -> None:
    core_route.supervisor.running()
    core_route.supervisor.refuse(
        "POST",
        f"/addons/{SLUG}/start",
        REFUSAL,
        error_key="app_configuration_invalid_error",
    )

    text, _ = await _call(
        core_route.client,
        monkeypatch,
        "ha_call_service",
        {"domain": "hassio", "service": "app_start", "data": {"app": SLUG}},
        redact,
    )

    shown = f"{REASON}. Got {REDACTED_OPTIONS}" if redact else REFUSAL
    assert shown in json.loads(text)["error"]["message"]
    # ``ha_report_issue`` returns these entries.
    [logged] = [e for e in get_recent_logs() if e["tool_name"] == "ha_call_service"]
    assert ("q7w" in logged["error_message"]) is not redact
