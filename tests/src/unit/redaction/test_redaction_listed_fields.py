"""A name the operator lists is redacted as a field of any tool answer (#3498).

``redact_app_option_keys`` names app options; a name listed without a scope
also names a field of every tool answer, and ``<entity_id>:<name>`` a field of
that entity's record. A write that sends a redaction placeholder back is
refused, since such a read can now come from any tool.

The server is the real one, called over MCP as a client calls it; the states
are a real ``hass``'s.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import REDACTED_EMPTY, REDACTED_SET

from .._real_server import build_server


async def _call(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    *,
    keys: str = "",
    redact: bool = True,
    tool_search: bool = False,
) -> tuple[str, Any, bool]:
    """The text the client reads, the structured content, and whether the
    call failed as an MCP error."""
    monkeypatch.setenv("REDACT_SECRETS", "true" if redact else "false")
    monkeypatch.setenv("REDACT_APP_OPTION_KEYS", keys)
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true" if tool_search else "false")
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    (block,) = result.content
    return block.text, result.structured_content, result.is_error


@pytest.mark.parametrize(
    ("keys", "redact", "hidden"),
    [
        ("access_token", True, {"sensor.front", "sensor.back"}),
        ("sensor.front:access_token", True, {"sensor.front"}),
        ("app:access_token", True, set()),
        ("access_token", False, set()),
    ],
    ids=["every answer", "one entity", "app options only", "redaction off"],
)
async def test_a_listed_field_is_hidden_where_its_entry_applies(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    keys: str,
    redact: bool,
    hidden: set[str],
) -> None:
    tokens = {"sensor.front": "token-front", "sensor.back": "token-back"}
    for entity_id, token in tokens.items():
        hass.states.async_set(entity_id, "on", {"access_token": token, "ok": "x"})

    for entity_id, token in tokens.items():
        text, structured, _ = await _call(
            core_client,
            monkeypatch,
            "ha_get_state",
            {"entity_id": entity_id},
            keys=keys,
            redact=redact,
        )

        shown = REDACTED_SET if entity_id in hidden else token
        assert structured["data"]["attributes"] == {"access_token": shown, "ok": "x"}
        assert (token in text) is (entity_id not in hidden)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (
            "ha_get_state",
            {"entity_id": "input_boolean.front", "fields": ["attributes"]},
        ),
        (
            "ha_call_service",
            {
                "domain": "input_boolean",
                "service": "turn_on",
                "data": {"entity_id": "input_boolean.front"},
                "result_fields": ["attributes"],
            },
        ),
        (
            "ha_search",
            {
                "domain_filter": "input_boolean",
                "result_fields": ["friendly_name"],
            },
        ),
    ],
    ids=["a state", "a service result", "a search"],
)
async def test_an_entitys_listed_field_is_hidden_when_the_caller_leaves_its_id_out(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    config = {"input_boolean": {"front": {"name": "Secret Door"}}}
    assert await async_setup_component(hass, "input_boolean", config)

    text, _, is_error = await _call(
        core_client,
        monkeypatch,
        tool,
        arguments,
        keys="input_boolean.front:friendly_name",
    )

    assert not is_error, text
    assert "Secret Door" not in text
    assert REDACTED_SET in text
    assert "_redact_entity_id" not in text


@pytest.mark.parametrize("keys", ["platform", "sensor.front:platform"])
async def test_a_listed_name_does_not_keep_a_projected_webhook_id_visible(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    keys: str,
) -> None:
    """The built-in redaction finds a webhook id by the ``platform`` beside it."""
    hook = {"platform": "webhook", "webhook_id": "secret-hook"}
    hass.states.async_set("sensor.front", "on", {"trigger": hook})

    text, structured, is_error = await _call(
        core_client,
        monkeypatch,
        "ha_get_state",
        {"entity_id": "sensor.front", "fields": ["attributes"]},
        keys=keys,
    )

    assert not is_error, text
    assert structured["data"]["attributes"]["trigger"] == {
        "platform": REDACTED_SET,
        "webhook_id": REDACTED_SET,
    }
    assert "secret-hook" not in text


async def test_a_projected_read_is_as_before_with_nothing_listed(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The built-in redaction needs the template to know the variable is an id."""
    config = {
        "trigger_variables": {"hook": "secret-hook"},
        "triggers": [{"trigger": "webhook", "webhook_id": "{{ hook }}"}],
    }
    hass.states.async_set("sensor.front", "on", {"config": config})

    text, _, is_error = await _call(
        core_client,
        monkeypatch,
        "ha_get_state",
        {"entity_id": "sensor.front", "fields": ["attributes"]},
    )

    assert not is_error, text
    assert "secret-hook" not in text


async def test_a_listed_group_keeps_its_names_and_which_values_are_empty(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upload = {"password": "", "logins": [{"user": "ann"}]}
    hass.states.async_set("sensor.front", "on", {"upload": upload})

    _, structured, _ = await _call(
        core_client,
        monkeypatch,
        "ha_get_state",
        {"entity_id": "sensor.front"},
        keys="upload",
    )

    assert structured["data"]["attributes"]["upload"] == {
        "password": REDACTED_EMPTY,
        "logins": [{"user": REDACTED_SET}],
    }


@pytest.mark.parametrize(
    ("keys", "redact", "refused"),
    [
        ("access_token", True, True),
        ("access_token", False, True),
        ("://*@", True, True),
        ("", True, False),
    ],
    ids=["a field listed", "redaction off again", "a pattern listed", "nothing listed"],
)
async def test_a_write_that_sends_a_redaction_placeholder_is_refused(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    keys: str,
    redact: bool,
    refused: bool,
) -> None:
    """A redacted read saved back would store the placeholder over the value.
    With no field listed the write is sent as before."""
    assert await async_setup_component(hass, "persistent_notification", {})
    with patch.object(
        core_client,
        "call_service_over_rest",
        AsyncMock(wraps=core_client.call_service_over_rest),
    ) as call_service:
        text, _, is_error = await _call(
            core_client,
            monkeypatch,
            "ha_call_service",
            {
                "domain": "persistent_notification",
                "service": "create",
                "data": {"message": REDACTED_SET},
            },
            keys=keys,
            redact=redact,
        )

    assert is_error is refused, text
    assert ("redaction placeholders at: data.message" in text) is refused
    assert call_service.called is not refused


async def test_a_placeholder_escaped_inside_json_text_is_refused_too(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client may send an object as JSON text, and escape ``<`` and ``>`` in it."""
    data = json.dumps({"message": REDACTED_SET})
    data = data.replace("<", "\\u003c").replace(">", "\\u003e")

    text, _, is_error = await _call(
        core_client,
        monkeypatch,
        "ha_call_service",
        {"domain": "persistent_notification", "service": "create", "data": data},
        keys="access_token",
    )

    assert is_error
    assert "redaction placeholders at: data.message" in text


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("ha_search", {"query": REDACTED_SET}),
        ("ha_manage_theme", {"action": "list", "theme_name": REDACTED_SET}),
    ],
    ids=["a read tool", "the read action of a mixed tool"],
)
async def test_a_read_may_quote_a_redaction_placeholder(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    """``ha_report_issue`` quotes redacted answers, so a read is not refused."""
    assert await async_setup_component(hass, "frontend", {})

    text, _, is_error = await _call(
        core_client, monkeypatch, tool, arguments, keys="access_token"
    )

    assert not is_error, text


@pytest.mark.parametrize(
    ("inner", "arguments", "refused"),
    [
        ("ha_manage_theme", {"action": "list", "theme_name": REDACTED_SET}, False),
        (
            "ha_call_service",
            {
                "domain": "persistent_notification",
                "service": "create",
                "data": {"message": REDACTED_SET},
            },
            True,
        ),
    ],
    ids=["a read action", "a write"],
)
async def test_a_call_through_the_write_proxy_is_judged_by_the_tool_inside(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    inner: str,
    arguments: dict[str, Any],
    refused: bool,
) -> None:
    assert await async_setup_component(hass, "frontend", {})

    text, _, is_error = await _call(
        core_client,
        monkeypatch,
        "ha_call_write_tool",
        {"name": inner, "arguments": arguments},
        keys="access_token",
        tool_search=True,
    )

    assert is_error is refused, text
    assert ("redaction placeholders" in text) is refused


async def test_a_listed_field_is_hidden_in_a_tool_error_too(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    text, _, is_error = await _call(
        core_client,
        monkeypatch,
        "ha_get_automation_traces",
        {"entity_id": "sensor.front"},
        keys="entity_id",
    )

    assert is_error
    assert json.loads(text)["entity_id"] == REDACTED_SET
