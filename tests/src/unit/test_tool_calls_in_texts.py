"""A tool call written in a hint, error or description must be one an agent can make.

A text such as ``ha_get_state(entity_id=...)`` tells the agent what to call
next. When the tool was renamed or the parameter never existed, the agent
follows it into a refusal. This reads every string of the server and the
component and checks each ``ha_name(...)`` against the tools the server lists.
"""

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from ha_mcp._vendor.fastmcp import Client

_ROOT = Path(__file__).resolve().parents[3]
_TREES = ("src/ha_mcp", "custom_components/ha_mcp_tools")
_NOT_OURS = ("/_vendor/", "/_bundled/", "/bundle/")

# The second listing adds the tool-search proxies, which replace the catalog.
_LISTINGS = (
    (
        "ENABLE_BETA_FEATURES",
        "ENABLE_CODE_MODE",
        "ENABLE_SECURITY_POLICY_TOOL",
        "ENABLE_YAML_CONFIG_EDITING",
        "HAMCP_ENABLE_DASHBOARD_SCREENSHOT",
        "HAMCP_ENABLE_DEV_MODE",
        "HAMCP_ENABLE_FILESYSTEM_TOOLS",
    ),
    ("ENABLE_TOOL_SEARCH",),
)

_CALL = re.compile(r"\b(ha_[a-z0-9_]+)\(([^()]*)")
_KEYWORD = re.compile(r"(?:^|[\s,])([a-z_][a-z0-9_]*)\s*=(?!=)")
# Parameters are read with quoted argument values emptied: a bracket or "=" in
# one is not the call's. Tool names are read from the text as written.
_QUOTED_VALUE = re.compile(r"=\s*(?:\"[^\"]*\"|'[^']*')")


async def _tool_parameters(monkeypatch: pytest.MonkeyPatch) -> dict[str, set[str]]:
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", "unused")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "")
    from ha_mcp.config import reset_global_settings
    from ha_mcp.server import HomeAssistantSmartMCPServer

    parameters: dict[str, set[str]] = {}
    for flags in _LISTINGS:
        with monkeypatch.context() as listing:
            for flag in flags:
                listing.setenv(flag, "true")
            reset_global_settings()
            async with Client(HomeAssistantSmartMCPServer().mcp) as client:
                for tool in await client.list_tools():
                    parameters[tool.name] = set(tool.inputSchema.get("properties", {}))
    reset_global_settings()
    return parameters


def _texts(tree: ast.AST) -> list[tuple[int, str]]:
    """Every string of a module; a formatted value reads as ``...``."""
    texts: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = [
                part.value if isinstance(part, ast.Constant) else "..."
                for part in node.values
            ]
            texts.append((node.lineno, "".join(str(part) for part in parts)))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            texts.append((node.lineno, node.value))
    return texts


def _wrong_in(text: str, parameters: dict[str, set[str]]) -> list[str]:
    wrong = [
        f"{name}() is not a tool"
        for name, _ in _CALL.findall(text)
        if name not in parameters
    ]
    for name, arguments in _CALL.findall(_QUOTED_VALUE.sub('=""', text)):
        wrong.extend(
            f"{name}() has no parameter {keyword!r}"
            for keyword in _KEYWORD.findall(arguments)
            if name in parameters and keyword not in parameters[name]
        )
    return wrong


def _wrong_calls(parameters: dict[str, set[str]]) -> list[str]:
    wrong: list[str] = []
    for tree_name in _TREES:
        for path in sorted((_ROOT / tree_name).rglob("*.py")):
            where = path.relative_to(_ROOT).as_posix()
            if any(part in f"/{where}" for part in _NOT_OURS):
                continue
            module: Any = ast.parse(path.read_text(encoding="utf-8"))
            for line, text in _texts(module):
                wrong.extend(
                    f"{where}:{line}: {found}" for found in _wrong_in(text, parameters)
                )
    return wrong


async def test_a_tool_call_written_in_a_text_can_be_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parameters = await _tool_parameters(monkeypatch)
    assert "ha_search_tools" in parameters
    assert "ha_dev_manage_mcp_server" in parameters

    wrong = _wrong_calls(parameters)

    assert not wrong, "\n".join(wrong)
