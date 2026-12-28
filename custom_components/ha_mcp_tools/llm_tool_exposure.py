"""Read the server's per-tool LLM API exposure stamp (#1745).

The server stamps every ``tools/list`` entry with
``_meta.ha_mcp = {llm_api_exposed, pinned, params}`` (see
``src/ha_mcp/llm_exposure.py``); :mod:`llm_api` filters on it. This module
holds the stamp keys and the split of a raw tool list into exposed tools
and pinned names.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# The server-side stamp this module filters on (mirrors
# src/ha_mcp/llm_exposure.py — keep the names in sync).
META_NAMESPACE = "ha_mcp"
META_EXPOSED_KEY = "llm_api_exposed"
META_PINNED_KEY = "pinned"
# The server's one-line parameter summary for compact search hits (#2633).
META_PARAMS_KEY = "params"


def _tool_meta_namespace(tool: Any) -> dict[str, Any]:
    """Return the server's ``_meta.ha_mcp`` stamp of the tool."""
    namespace: dict[str, Any] = (tool.meta or {}).get(META_NAMESPACE) or {}
    return namespace


def partition_tools(tools: Iterable[Any]) -> tuple[list[Any], set[str]]:
    """Split a raw tools/list into (exposed tools, pinned names) by the server's stamp."""
    exposed: list[Any] = []
    pinned: set[str] = set()
    for tool in tools:
        namespace = _tool_meta_namespace(tool)
        if namespace.get(META_PINNED_KEY):
            pinned.add(tool.name)
        if namespace.get(META_EXPOSED_KEY):
            exposed.append(tool)
    return exposed, pinned
