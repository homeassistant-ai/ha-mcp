"""A forwarded tool result carries its structured content once (#3249).

FastMCP sends a returned dict both as ``structuredContent`` and as a text
block holding its JSON. Through the Home Assistant LLM API the agent would
carry both copies through every later turn, so the component drops a text
block that only restates the structured content and keeps everything else.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from mcp import types

from custom_components.ha_mcp_tools.const import EXPOSURE_TOOL_SEARCH

from ._llm_api_server import (
    ServedTool,
    api_instance,
    call,
    mirrored_tool,
    payload,
    serve,
    tool_named,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")

_STRUCTURED = {"success": True, "count": 1, "items": [{"entity_id": "light.k"}]}
_COPY = '{"success": true, "count": 1, "items": [{"entity_id": "light.k"}]}'
_IMAGE = {"type": "image", "data": "aGk=", "mimeType": "image/png"}


def _result(
    content: list[dict[str, Any]], *, is_error: bool = False
) -> types.CallToolResult:
    return types.CallToolResult.model_validate(
        {"content": content, "structuredContent": _STRUCTURED, "isError": is_error}
    )


async def test_the_agent_gets_the_structured_result_once_not_twice(
    hass: HomeAssistant,
) -> None:
    async with serve(
        [ServedTool(result=_result([{"type": "text", "text": _COPY}]))]
    ) as srv:
        dumped = payload(await call(hass, mirrored_tool(srv.port), {}))

    assert dumped["content"] == []
    assert dumped["structuredContent"] == _STRUCTURED


async def test_a_tool_called_through_tool_search_also_gets_it_once(
    hass: HomeAssistant,
) -> None:
    served = ServedTool(result=_result([{"type": "text", "text": _COPY}]))
    async with serve([served]) as srv:
        instance = await api_instance(hass, srv.port, EXPOSURE_TOOL_SEARCH)
        result = await call(
            hass,
            tool_named(instance, "ha_call_tool"),
            {"name": "ha_search", "arguments": {}},
        )

    assert payload(result)["content"] == []


@pytest.mark.parametrize(
    "block",
    [
        pytest.param({"type": "text", "text": "found one light"}, id="prose"),
        pytest.param({"type": "text", "text": '{"success": false}'}, id="other-json"),
        pytest.param(
            {"type": "text", "text": _COPY.replace("true", "1")},
            id="equal-only-loosely",
        ),
        pytest.param(
            {"type": "text", "text": _COPY, "_meta": {"note": "x"}}, id="with-meta"
        ),
        pytest.param(
            {"type": "text", "text": _COPY, "annotations": {"priority": 1.0}},
            id="with-annotations",
        ),
    ],
)
async def test_a_text_block_that_says_more_than_the_structured_result_is_kept(
    hass: HomeAssistant, block: dict[str, Any]
) -> None:
    async with serve([ServedTool(result=_result([block]))]) as srv:
        dumped = payload(await call(hass, mirrored_tool(srv.port), {}))

    assert len(dumped["content"]) == 1
    assert dumped["content"][0]["text"] == block["text"]


async def test_an_image_beside_the_copy_is_kept(hass: HomeAssistant) -> None:
    content = [_IMAGE, {"type": "text", "text": _COPY}]
    async with serve([ServedTool(result=_result(content))]) as srv:
        dumped = payload(await call(hass, mirrored_tool(srv.port), {}))

    assert dumped["content"] == [_IMAGE]


async def test_a_failed_call_still_reads_as_failed_without_the_copy(
    hass: HomeAssistant,
) -> None:
    content = [{"type": "text", "text": _COPY}]
    async with serve([ServedTool(result=_result(content, is_error=True))]) as srv:
        result = await call(hass, mirrored_tool(srv.port), {})

    assert result.error is True
    assert payload(result)["isError"] is True
    assert payload(result)["content"] == []
