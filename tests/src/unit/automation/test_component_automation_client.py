"""The server's client for ``ha_mcp_tools/automation_config``.

Every reply the server cannot use is a fallback to Core's REST/WebSocket API,
never an error; and the names it sends are the ones the component registers.
The client runs against a real ``hass`` with the component's commands, so the
replies are the component's, delivered by Core's WebSocket API.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools import automation_config
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.tools import component_api, component_automation, component_config_reads

from .._component_core import ws_call
from .._component_frames import BOTH_SETTINGS
from .._tool_errors import rejected_call_body


class TestFallbacks:
    @pytest.mark.legacy_component_fallback
    async def test_lost_answer_falls_back(
        self,
        component_core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Nothing was written, so a dropped socket is a fallback, not a
        failed write."""
        monkeypatch.setattr(
            component_core_client,
            "run_ws_command",
            AsyncMock(side_effect=HomeAssistantConnectionError("socket closed")),
        )
        assert (
            await component_automation.automation_validate(component_core_client, {})
            is None
        )

    @BOTH_SETTINGS
    async def test_failed_command_is_the_error_and_keeps_the_handshake(
        self,
        component_core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
        fallback: bool,
    ) -> None:
        """Only ``unknown_command`` means the component lacks the command;
        dropping the cached handshake on any failure would re-probe on
        every call."""
        # A Core build with neither automation validator.
        parts = automation_config.core_parts()
        parts.validate = parts.validate_or_raise = None
        monkeypatch.setattr(automation_config, "core_parts", lambda: parts)
        before = await component_api.get_component_caps(component_core_client)
        verdict = component_automation.automation_validate(component_core_client, {})
        if fallback:
            assert await verdict is None
        else:
            body = await rejected_call_body(verdict)
            assert body["component_path"] == component_automation.WS_AUTOMATION_CONFIG
        assert await component_api.get_component_caps(component_core_client) is before

    @pytest.mark.legacy_component_fallback
    async def test_unavailable_falls_back_and_logs_why(
        self,
        component_core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A component that cannot reach part of Core silently lost every
        bridge answer; the log names the part it lacked."""
        # A Core build with neither automation validator.
        parts = automation_config.core_parts()
        parts.validate = parts.validate_or_raise = None
        monkeypatch.setattr(automation_config, "core_parts", lambda: parts)
        reason = "This Home Assistant has no automation validator"
        with caplog.at_level(logging.WARNING, logger=component_automation.__name__):
            got = await component_automation.automation_validate(
                component_core_client, {}
            )
        assert got is None
        assert any(
            r.levelno == logging.WARNING and reason in r.getMessage()
            for r in caplog.records
        )


class TestCrossSeam:
    async def test_server_sends_the_command_the_component_registers(
        self, component_ws: MockHAClientWebSocket
    ) -> None:
        reply = await ws_call(
            component_ws,
            component_automation.WS_AUTOMATION_CONFIG,
            action="lookup",
            entity_id="automation.nothing",
        )
        assert reply["success"], reply

    async def test_server_asks_for_references_by_what_the_component_serves(
        self, component_ws: MockHAClientWebSocket
    ) -> None:
        """A renamed command would leave every reference unchecked."""
        reply = await ws_call(
            component_ws,
            component_config_reads.WS_CONFIG_REFERENCES,
            kind="automation",
            config={},
        )
        assert reply.get("error", {}).get("code") != "unknown_command", reply
