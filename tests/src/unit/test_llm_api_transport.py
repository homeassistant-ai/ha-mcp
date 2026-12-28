"""The LLM API's loopback transport and result keys on Core's shared MCP SDK."""

from __future__ import annotations

import importlib
import sys
from typing import Any

import httpx2
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from mcp import MCPError, types
from mcp.client import streamable_http

from custom_components.ha_mcp_tools import llm_api
from custom_components.ha_mcp_tools.const import EXPOSURE_FULL

from ._llm_api_server import (
    ServedTool,
    api_instance,
    call,
    mirrored_tool,
    payload,
    refused_port,
    serve,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")


def _watch_transport_clients(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record the ``http_client`` the component hands the SDK transport."""
    real = streamable_http.streamable_http_client
    handed: list[Any] = []

    def recording(url: str, *, http_client: Any = None, **kwargs: Any) -> Any:
        handed.append(http_client)
        return real(url, http_client=http_client, **kwargs)

    monkeypatch.setattr(streamable_http, "streamable_http_client", recording)
    return handed


def _watch_http_clients(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record the constructor arguments of every httpx2 client built.

    ``verify`` has no public accessor on a constructed client, so pinning it
    needs the call itself. The clients are real subclasses, so the SDK still
    drives a fully working client.
    """
    built: list[dict[str, Any]] = []

    class Spy(httpx2.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            built.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", Spy)
    return built


class TestLoopbackClient:
    async def test_the_sdk_gets_its_own_client_with_a_generous_timeout(
        self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The SDK inherits the read timeout of the supplied HTTP client."""
        handed = _watch_transport_clients(monkeypatch)
        built = _watch_http_clients(monkeypatch)

        async with serve() as srv:
            await api_instance(hass, srv.port, EXPOSURE_FULL)

        [client] = handed
        assert isinstance(client, httpx2.AsyncClient)
        assert client.timeout.read is not None
        assert client.timeout.read >= llm_api.CALL_TOOL_TIMEOUT_SECONDS
        # An environment proxy would both misroute the call and leak the
        # secret path in its URL to the proxy.
        assert client.trust_env is False
        # Loopback is plain HTTP; building a CA bundle would read files on the
        # event loop for nothing.
        assert [b["verify"] for b in built] == [False]
        # Scoped to the one session.
        assert client.is_closed

    async def test_an_environment_proxy_is_not_consulted_for_the_loopback_call(
        self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with refused_port() as proxy_port:
            dead_proxy = f"http://127.0.0.1:{proxy_port}"
            for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
                monkeypatch.setenv(name, dead_proxy)
            for name in ("NO_PROXY", "no_proxy"):
                monkeypatch.delenv(name, raising=False)

            async with serve() as srv:
                # Control: a client that trusts the environment does take the proxy.
                async with httpx2.AsyncClient() as trusting:
                    with pytest.raises(httpx2.HTTPError):
                        await trusting.post(f"http://127.0.0.1:{srv.port}/private_x")

                instance = await api_instance(hass, srv.port, EXPOSURE_FULL)

            assert [tool.name for tool in instance.tools] == ["ha_search"]

    async def test_a_protocol_error_is_a_transport_failure(
        self, hass: HomeAssistant
    ) -> None:
        error = MCPError(code=-32000, message="boom")

        async with serve(list_error=error) as srv:
            with pytest.raises(HomeAssistantError, match="Could not reach"):
                await api_instance(hass, srv.port, EXPOSURE_FULL)

    async def test_forwarded_result_keys_and_nested_metadata_are_preserved(
        self, hass: HomeAssistant
    ) -> None:
        attributes = {"attributes": {"_meta": 1, "meta": 2}}
        result = types.CallToolResult.model_validate(
            {
                "content": [
                    {"type": "text", "text": "ok", "_meta": {"_meta": "x"}},
                ],
                "structuredContent": attributes,
                "isError": False,
                "_meta": {"nested": {"_meta": "y"}},
            }
        )

        async with serve([ServedTool(result=result)]) as srv:
            dumped = payload(await call(hass, mirrored_tool(srv.port), {}))

        assert set(dumped) == {"content", "structuredContent", "isError", "meta"}
        assert dumped["isError"] is False
        assert dumped["structuredContent"] == attributes
        assert dumped["meta"] == {"nested": {"_meta": "y"}}
        assert dumped["content"][0]["meta"] == {"_meta": "x"}

    async def test_transport_errors_are_read_without_importing_on_the_loop(
        self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Mapping a failure runs on the event loop, where Home Assistant flags
        an import: the error classes come from what the SDK already loaded."""
        real_import_module = importlib.import_module

        def never_loads(name: str, package: str | None = None) -> Any:
            if name in {"httpx2", "mcp"} and name not in sys.modules:
                raise AssertionError(f"imported {name} on the event loop")
            return real_import_module(name, package)

        monkeypatch.setattr(importlib, "import_module", never_loads)

        with (
            refused_port() as port,
            pytest.raises(HomeAssistantError, match="Could not reach"),
        ):
            await api_instance(hass, port, EXPOSURE_FULL)
