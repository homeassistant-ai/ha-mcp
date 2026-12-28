"""MRTR eligibility follows the canonical tool name behind an instance prefix."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from ha_mcp._vendor.mcp_types import ClientCapabilities, ElicitationCapability
from ha_mcp.instance_identifier import use_instance_identifier
from ha_mcp.policy.mrtr import supports_mrtr


def test_supports_mrtr_accepts_prefixed_wire_names() -> None:
    caps = ClientCapabilities(elicitation=ElicitationCapability())

    def context(wire_name: str, message_name: str, arguments: Any) -> Any:
        return SimpleNamespace(
            message=SimpleNamespace(name=message_name, arguments=arguments),
            fastmcp_context=SimpleNamespace(
                request_context=SimpleNamespace(
                    protocol_version="2026-07-28",
                    _srctx=SimpleNamespace(
                        params={"name": wire_name, "arguments": arguments}
                    ),
                    session=SimpleNamespace(client_capabilities=caps),
                )
            ),
        )

    with use_instance_identifier("7"):
        assert supports_mrtr(context("ha7_call_service", "ha_call_service", {}))
        assert supports_mrtr(
            context(
                "ha7_call_read_tool",
                "ha_get_state",
                {"name": "ha7_get_state", "arguments": {"entity_id": "light.kitchen"}},
            )
        )
