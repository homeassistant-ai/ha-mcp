"""An entry of ``redact_app_option_keys`` with a ``*`` hides text (#3567).

``://*@`` hides the credentials in any URL a tool answer holds, in a field, in
the middle of a log text and in a tool error. The server is the real one, called
over MCP; the states are a real ``hass``'s.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import register_known_secret_values

from .._real_server import build_server
from .._redaction_registry import clean_registry as clean_registry

URL_CREDENTIALS = "://*@"


async def _call(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    *,
    keys: str,
    redact: bool = True,
    fails: bool = False,
) -> tuple[Any, Any]:
    """The JSON in the text the client reads, and the structured content."""
    monkeypatch.setenv("REDACT_SECRETS", "true" if redact else "false")
    monkeypatch.setenv("REDACT_APP_OPTION_KEYS", keys)
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    (block,) = result.content
    assert result.is_error is fails, block.text
    return json.loads(block.text), result.structured_content


@pytest.mark.parametrize(
    ("keys", "stored", "shown"),
    [
        (
            URL_CREDENTIALS,
            "https://user:token@github.com/o/r",
            "https://<redacted>@github.com/o/r",
        ),
        (
            URL_CREDENTIALS,
            "https://token@github.com/o/r",
            "https://<redacted>@github.com/o/r",
        ),
        (
            URL_CREDENTIALS,
            "rtsp://admin:p@ss@10.0.0.2/live?to=a@b",
            "rtsp://<redacted>@10.0.0.2/live?to=a@b",
        ),
        (URL_CREDENTIALS, "https://example.com/@name", "https://example.com/@name"),
        (
            URL_CREDENTIALS,
            "from https://a:b@one.example/x\nto https://two.example\nc@d",
            "from https://<redacted>@one.example/x\nto https://two.example\nc@d",
        ),
        (
            URL_CREDENTIALS,
            '{"site":"https://one.example","mail":"a@b"}',
            '{"site":"https://one.example","mail":"a@b"}',
        ),
        ("sig=*", "/api?sig=ab/cd+e= next", "/api?sig=<redacted> next"),
        ('password="*"', 'a password="abc" b', 'a password="<redacted>" b'),
        (
            'password="*"',
            '"password=\\"abc\\" b"',
            '"password=\\"<redacted>\\" b"',
        ),
        (
            URL_CREDENTIALS,
            "rtsp://admin:pass#1?x@10.0.0.2/live",
            "rtsp://<redacted>@10.0.0.2/live",
        ),
        ("://*@,sig=*", "://*@,sig=*", "://*@,sig=*"),
        ("*", "plain", "plain"),
        ("ok, ://*@", "https://a:b@c", "https://<redacted>@c"),
    ],
    ids=[
        "user and token",
        "token only",
        "an @ in the password",
        "an @ in the path",
        "text of several lines",
        "JSON text without credentials",
        "a slash in an open-ended value",
        "quotes in the pattern",
        "text that is one JSON string",
        "a raw # and ? in the password",
        "the list itself",
        "a lone star is no pattern",
        "beside a name",
    ],
)
async def test_a_pattern_hides_what_its_star_stands_for(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    keys: str,
    stored: str,
    shown: str,
) -> None:
    hass.states.async_set("sensor.front", "on", {"note": stored})

    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_get_state",
        {"entity_id": "sensor.front"},
        keys=keys,
    )

    assert structured["data"]["attributes"]["note"] == shown
    assert text["data"]["attributes"]["note"] == shown


@pytest.mark.parametrize(
    ("secret", "keys", "stored", "shown"),
    [
        (
            "https://user:token@hooks.example/private-path",
            URL_CREDENTIALS,
            "to https://user:token@hooks.example/private-path now",
            "to <redacted> now",
        ),
        (
            "password",
            'password="*"',
            'a password="abc" b',
            'a <redacted>="<redacted>" b',
        ),
        (
            '{"url":"https://a:b@host","private":"value"}',
            URL_CREDENTIALS,
            '{"url":"https://a:b@host","private":"value"}',
            "<redacted>",
        ),
        (
            '{"token":"secret-token"}',
            'password="*"',
            '{"nested":{"token":"secret-token"},"note":"password=\\"abc\\""}',
            json.dumps(
                {"nested": "<redacted>", "note": 'password="<redacted>"'}, indent=2
            ),
        ),
    ],
    ids=[
        "a match inside the secret",
        "the secret inside the pattern",
        "a match inside a secret that is JSON",
        "a match beside a secret that is JSON",
    ],
)
async def test_a_known_secret_and_a_pattern_do_not_uncover_each_other(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    secret: str,
    keys: str,
    stored: str,
    shown: str,
) -> None:
    register_known_secret_values([secret])
    hass.states.async_set("sensor.front", "on", {"note": stored})

    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_get_state",
        {"entity_id": "sensor.front"},
        keys=keys,
    )

    assert structured["data"]["attributes"]["note"] == shown
    assert text["data"]["attributes"]["note"] == shown


async def test_the_longer_of_two_overlapping_secrets_is_hidden_beside_a_pattern(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inner = '{"key":"value"}'
    register_known_secret_values([inner, f"prefix{inner}suffix"])
    hass.states.async_set("sensor.front", "on", {"note": f"x prefix{inner}suffix y"})

    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_get_state",
        {"entity_id": "sensor.front"},
        keys=URL_CREDENTIALS,
    )

    assert structured["data"]["attributes"]["note"] == "x <redacted> y"
    assert text["data"]["attributes"]["note"] == "x <redacted> y"


async def test_a_pattern_does_nothing_while_redaction_is_off(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("sensor.front", "on", {"note": "https://a:b@c"})

    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_get_state",
        {"entity_id": "sensor.front"},
        keys=URL_CREDENTIALS,
        redact=False,
    )

    assert text["data"]["attributes"]["note"] == "https://a:b@c"


async def test_a_pattern_applies_to_a_tool_error(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_get_automation_traces",
        {"entity_id": "https://user:token@github.com/o/r"},
        keys=URL_CREDENTIALS,
        fails=True,
    )

    assert text["entity_id"] == "https://<redacted>@github.com/o/r"
