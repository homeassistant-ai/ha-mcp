"""Code Mode's ``ws_send`` answers sandbox code with a flag, not an exception.

Every answer is Core's: the sandbox sends the command through the real tool.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.websocket_api import commands
from homeassistant.components.websocket_api.const import ERR_UNKNOWN_COMMAND
from homeassistant.helpers import event as event_helper

from ha_mcp.client import ws_command
from ha_mcp.client.rest_client import HomeAssistantClient

from ._code_mode import run_custom_tool


async def _ws_send(
    client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch, **message: Any
) -> dict[str, Any]:
    reply: dict[str, Any] = await run_custom_tool(
        client, monkeypatch, f"await ws_send({message!r})"
    )
    return reply


async def test_an_answer_is_under_result(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = await _ws_send(core_client, monkeypatch, type="get_config")

    assert reply["success"] is True
    assert reply["result"]["state"] == "RUNNING"


async def test_a_refusal_keeps_cores_code_beside_the_flag(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = await _ws_send(core_client, monkeypatch, type="no_such/command")

    assert reply["success"] is False
    assert "Unknown command" in reply["error"]
    assert reply["error_code"] == ERR_UNKNOWN_COMMAND


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"template": "{{ 1 + 1 }}"}, {"success": True, "result": 2}),
        (
            {"template": "{{ 1 / 0 }}"},
            {"success": False, "error_code": "template_error"},
        ),
    ],
    ids=["rendered", "failed"],
)
async def test_a_render_names_its_template_beside_the_verdict(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    message: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    reply = await _ws_send(core_client, monkeypatch, type="render_template", **message)

    assert reply["template"] == message["template"]
    assert {key: reply.get(key) for key in expected} == expected


async def test_a_render_core_starts_but_never_reports_has_no_verdict(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core took the command, so it is no lost connection and no template error."""
    track = event_helper.async_track_template_result

    def track_silently(core: Any, templates: Any, action: Any, **more: Any) -> Any:
        """Core's own tracker, whose results never reach the command."""
        return track(core, templates, lambda *_: None, **more)

    monkeypatch.setattr(commands, "async_track_template_result", track_silently)
    monkeypatch.setattr(ws_command, "RENDER_VERDICT_GRACE_S", 0.2)

    reply = await _ws_send(
        core_client, monkeypatch, type="render_template", template="{{ 1 }}", timeout=1
    )

    assert reply["success"] is False
    assert reply["no_verdict"] is True


async def test_a_message_that_cannot_be_sent_has_the_flag_too(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = await _ws_send(core_client, monkeypatch, type="get_states", filter={1, 2})

    assert reply["success"] is False
    assert "JSON serializable" in reply["error"]


async def test_a_render_that_cannot_be_sent_is_no_template_error(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = {"type": "render_template", "template": "{{ 1 }}", "timeout": "abc"}
    reply = await _ws_send(core_client, monkeypatch, **message)

    assert reply["success"] is False
    assert reply["client_error"] is True
    assert reply["template"] == "{{ 1 }}"


async def test_a_ping_is_answered_with_cores_pong(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = await _ws_send(core_client, monkeypatch, type="ping")

    assert reply == {"success": True, "type": "pong"}
