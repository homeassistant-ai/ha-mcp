"""Call proxies must not dispatch a tool Assist has hidden.

With Tool Search on, the proxies are Assist's route to unpinned tools.
The server proxy checks the target's category, not LLM-API exposure, so
the component has to refuse a hidden target before forwarding.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from custom_components.ha_mcp_tools.const import EXPOSURE_FULL, EXPOSURE_TOOL_SEARCH

from ._llm_api_server import ServedTool, api_instance, call, payload, serve, tool_named

pytestmark = pytest.mark.usefixtures("socket_enabled")


def _lead(prefix: str) -> str:
    return f"ha{prefix}_" if prefix else "ha_"


def _catalog(prefix: str) -> list[ServedTool]:
    lead = _lead(prefix)
    return [
        ServedTool(f"{lead}search", pinned=True),
        ServedTool(f"{lead}get_state", description="Get entity state"),
        ServedTool(f"{lead}restart", exposed=False),
        ServedTool(f"{lead}call_read_tool", pinned=True),
        ServedTool(f"{lead}call_write_tool", pinned=True),
    ]


def _proxy_args(target: str, arguments: dict[str, object]) -> dict[str, object]:
    return {"name": target, "arguments": arguments}


async def _invoke_proxy(
    hass: HomeAssistant,
    *,
    mode: str,
    via_call_tool: bool,
    proxy: str,
    arguments: dict[str, object],
) -> tuple[llm.ToolResult, list[tuple[str, dict[str, object]]]]:
    async with serve(_catalog("7" if proxy.startswith("ha7_") else "")) as srv:
        instance = await api_instance(hass, srv.port, mode)
        if via_call_tool:
            result = await call(
                hass,
                tool_named(instance, "ha_call_tool"),
                {"name": proxy, "arguments": arguments},
            )
        else:
            result = await call(hass, tool_named(instance, proxy), arguments)
        return result, list(srv.calls)


@pytest.mark.parametrize("prefix", ["", "7"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    ("mode", "via_call_tool"),
    [
        (EXPOSURE_TOOL_SEARCH, True),
        (EXPOSURE_TOOL_SEARCH, False),
        (EXPOSURE_FULL, False),
    ],
)
async def test_an_exposed_unpinned_target_runs_through_the_proxy(
    hass: HomeAssistant,
    prefix: str,
    nested: bool,
    mode: str,
    via_call_tool: bool,
) -> None:
    lead = _lead(prefix)
    proxy = f"{lead}call_read_tool"
    inner = _proxy_args(f"{lead}get_state", {"entity_id": "sun.sun"})
    arguments = _proxy_args(proxy, inner) if nested else inner
    result, calls = await _invoke_proxy(
        hass,
        mode=mode,
        via_call_tool=via_call_tool,
        proxy=proxy,
        arguments=arguments,
    )

    assert result.error is False
    assert calls == [(proxy, arguments)]


@pytest.mark.parametrize("prefix", ["", "7"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    ("mode", "via_call_tool"),
    [
        (EXPOSURE_TOOL_SEARCH, True),
        (EXPOSURE_TOOL_SEARCH, False),
        (EXPOSURE_FULL, False),
    ],
)
async def test_a_hidden_target_is_refused_through_the_proxy(
    hass: HomeAssistant,
    prefix: str,
    nested: bool,
    mode: str,
    via_call_tool: bool,
) -> None:
    lead = _lead(prefix)
    target = f"{lead}restart"
    proxy = f"{lead}call_write_tool"
    inner = _proxy_args(target, {"confirm": True})
    arguments = _proxy_args(proxy, inner) if nested else inner
    result, calls = await _invoke_proxy(
        hass,
        mode=mode,
        via_call_tool=via_call_tool,
        proxy=proxy,
        arguments=arguments,
    )

    assert calls == []
    assert result.error is True
    assert payload(result)["error"] == f"Unknown tool '{target}'."


async def test_a_canonical_target_matches_a_prefixed_exposed_name(
    hass: HomeAssistant,
) -> None:
    """The catalog may advertise ``ha7_get_state`` while the proxy call
    names ``ha_get_state``. Exposure compares the canonical names."""
    proxy = "ha7_call_read_tool"
    arguments = _proxy_args("ha_get_state", {"entity_id": "sun.sun"})
    result, calls = await _invoke_proxy(
        hass,
        mode=EXPOSURE_TOOL_SEARCH,
        via_call_tool=True,
        proxy=proxy,
        arguments=arguments,
    )

    assert result.error is False
    assert calls == [(proxy, arguments)]
