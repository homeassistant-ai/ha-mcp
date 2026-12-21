"""A real MCP server on loopback for the LLM API tests (issue #1745).

The component's one collaborator that is not Home Assistant is the in-process
ha-mcp server it reaches over loopback streamable HTTP. This module stands up
a small server speaking real MCP through the SDK's own server classes, so the
component's real client, transport and error mapping run against a real peer.
It lists what the real server stamps on ``tools/list``: per-tool
``_meta.ha_mcp`` exposure, the compact params line and initialize instructions.
"""

from __future__ import annotations

import asyncio
import copy
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any

import uvicorn
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.context import CallNext, HandlerResult
from pytest_homeassistant.common import MockConfigEntry
from starlette.applications import Starlette

from custom_components.ha_mcp_tools import llm_api
from custom_components.ha_mcp_tools.const import (
    DOMAIN,
    EXPOSURE_FULL,
    EXPOSURE_TOOL_SEARCH,
    OPT_LLM_API_EXPOSURE,
)

from ._llm_api_helpers import llm_context

SECRET_PATH = "/private_x"
ENTRY_ID = "entry-1745"
SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
}


@dataclass
class ServedTool:
    """One tool the server lists, with the stamp ha-mcp puts on it."""

    name: str = "ha_search"
    description: str | None = None
    input_schema: dict[str, Any] = field(
        default_factory=lambda: copy.deepcopy(SEARCH_SCHEMA)
    )
    exposed: bool = True
    pinned: bool = False
    stamped: bool = True
    params: str | None = "query (string)"
    annotations: dict[str, Any] | None = None
    result: types.CallToolResult | None = None

    def listing(self) -> types.Tool:
        namespace: dict[str, Any] = {
            "llm_api_exposed": self.exposed,
            "pinned": self.pinned,
        }
        if self.params is not None:
            namespace["params"] = self.params
        return types.Tool.model_validate(
            {
                "name": self.name,
                "description": self.description or f"{self.name} description",
                "inputSchema": self.input_schema,
                "annotations": self.annotations,
                "_meta": {"ha_mcp": namespace} if self.stamped else None,
            }
        )


@dataclass
class LoopbackServer:
    """What the test controls on the running server, and what it saw."""

    port: int = 0
    tools: list[ServedTool] = field(default_factory=lambda: [ServedTool()])
    call_delay: float = 0.0
    list_delay: float = 0.0
    list_error: BaseException | None = None
    listings: int = 0
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


async def _omit_tools(ctx: ServerRequestContext, call_next: CallNext) -> HandlerResult:
    """Bypass the SDK's server-side result validation to send a malformed reply."""
    if ctx.method == "tools/list":
        return {}
    return await call_next(ctx)


def _build_app(
    state: LoopbackServer, instructions: str | None, empty_list_answer: bool
) -> Starlette:
    async def list_tools(
        _ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        state.listings += 1
        if state.list_delay:
            await asyncio.sleep(state.list_delay)
        if state.list_error is not None:
            raise state.list_error
        return types.ListToolsResult(tools=[tool.listing() for tool in state.tools])

    async def call_tool(
        _ctx: ServerRequestContext, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        state.calls.append((params.name, params.arguments or {}))
        if state.call_delay:
            await asyncio.sleep(state.call_delay)
        served = next(t for t in state.tools if t.name == params.name)
        if served.result is not None:
            return served.result
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])

    server = Server(
        "ha-mcp-loopback-test",
        instructions=instructions,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    if empty_list_answer:
        server.middleware.append(_omit_tools)

    # JSON answers rather than SSE: the event-stream response keeps a shutdown
    # watcher task alive past the test, which Core's plugin refuses.
    app = server.streamable_http_app(
        streamable_http_path=SECRET_PATH, stateless_http=True, json_response=True
    )
    app.add_middleware(_CatalogPath, path=SECRET_PATH)
    return app


class _CatalogPath:
    """Serve ``/catalog/full`` and ``/catalog/search`` on the same tool list.

    The real server rewrites those suffixes onto the MCP path. The component
    lists ``/catalog/full`` to learn which proxy targets Assist may run.
    """

    def __init__(self, app: Any, path: str) -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            route = str(scope.get("path", "")).rstrip("/")
            if route in {f"{self.path}/catalog/full", f"{self.path}/catalog/search"}:
                scope = {**scope, "path": self.path, "raw_path": self.path.encode()}
        await self.app(scope, receive, send)


@asynccontextmanager
async def serve(
    tools: list[ServedTool] | None = None,
    *,
    instructions: str | None = "Use the skills-first workflow.",
    empty_list_answer: bool = False,
    list_error: BaseException | None = None,
) -> AsyncIterator[LoopbackServer]:
    """Run the server on a free loopback port until the block exits."""
    state = LoopbackServer(list_error=list_error)
    if tools is not None:
        state.tools = tools
    config = uvicorn.Config(
        _build_app(state, instructions, empty_list_answer),
        host="127.0.0.1",
        port=0,
        log_level="warning",
        lifespan="on",
        timeout_graceful_shutdown=1,
    )
    uvicorn_server = uvicorn.Server(config)
    task = asyncio.create_task(uvicorn_server.serve())
    try:
        while not uvicorn_server.started:
            if task.done():
                task.result()
            await asyncio.sleep(0.01)
        state.port = uvicorn_server.servers[0].sockets[0].getsockname()[1]
        yield state
    finally:
        uvicorn_server.should_exit = True
        await asyncio.wait_for(task, timeout=60)


@contextmanager
def refused_port() -> Iterator[int]:
    """Reserve a non-listening port so parallel tests cannot reuse it."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield int(sock.getsockname()[1])


async def register(
    hass: HomeAssistant, port: int, exposure: str = EXPOSURE_TOOL_SEARCH
) -> str:
    """Register the component's LLM API for the server on ``port``; its id."""
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    if entry is None:
        entry = MockConfigEntry(domain=DOMAIN, title="HA-MCP Server", entry_id=ENTRY_ID)
        entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={OPT_LLM_API_EXPOSURE: exposure}
    )
    await llm_api.async_register_llm_api(
        hass, entry, port=port, secret_path=SECRET_PATH
    )
    suffix = "" if exposure == EXPOSURE_FULL else "-toolsearch"
    return f"{DOMAIN}-{ENTRY_ID}{suffix}"


async def api_instance(
    hass: HomeAssistant, port: int, exposure: str = EXPOSURE_TOOL_SEARCH
) -> llm.APIInstance:
    """What a conversation agent gets from Core for the registered API."""
    api_id = await register(hass, port, exposure)
    return await llm.async_get_api(hass, api_id, llm_context())


def tool_named(instance: llm.APIInstance, name: str) -> llm.Tool:
    return next(tool for tool in instance.tools if tool.name == name)


async def call(
    hass: HomeAssistant, tool: llm.Tool, args: dict[str, Any]
) -> llm.ToolResult:
    """Call ``tool`` the way a conversation agent does."""
    result = await tool.async_call(hass, llm.ToolInput(tool.name, args), llm_context())
    assert isinstance(result, llm.ToolResult)
    return result


def mirrored_tool(port: int) -> llm_api.HaMcpTool:
    """The component's tool for ``ha_search`` on the server at ``port``."""
    return llm_api.HaMcpTool(
        "ha_search", "Search", vol.Schema({}), f"http://127.0.0.1:{port}{SECRET_PATH}"
    )


def payload(result: llm.ToolResult) -> dict[str, Any]:
    """The dict a tool answered with."""
    assert isinstance(result.data, dict)
    return result.data
