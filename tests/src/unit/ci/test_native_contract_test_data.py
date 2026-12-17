"""Native-contract ratchet, core-test-data: no Core code typed by hand in a
unit test for HA-MCP's code (tests/AGENTS.md: data handed to a pure helper is
got from Core). Each test builds a small repository and runs the ratchet's
entry point against it, with Core's vocabularies read from the installed Core.
"""

from __future__ import annotations

import json
from pathlib import Path

import homeassistant.components
import pytest
from homeassistant.components.http.websocket_api import ERR_BIND_FAILED
from homeassistant.components.websocket_api.const import (
    ERR_NOT_FOUND,
    ERR_UNAUTHORIZED,
)

from ._native_contract_repo import TOOL, _base, _check, _write
from ._native_contract_repo import repo as repo

UNIT_TEST = "tests/src/unit/test_under_test.py"
CODES = (
    "def code_of(code, **extra):\n    return code\n\n"
    "class Client:\n    def send(self, message):\n        return message\n"
)
HEAD = "import pytest\nfrom ha_mcp.tools.tool_under_test import Client, code_of\n\n"
NOT_FOUND = ERR_NOT_FOUND
SERVICE_NOT_FOUND = next(
    key
    for key in json.loads(
        (
            Path(homeassistant.components.__file__).parent
            / "homeassistant"
            / "strings.json"
        ).read_text("utf-8")
    )["exceptions"]
    if key == "service_not_found"
)


@pytest.mark.parametrize(
    "test",
    [
        f"def test_x():\n    code_of({NOT_FOUND!r})\n",
        f"def test_x():\n    code_of(None, translation_key={SERVICE_NOT_FOUND!r})\n",
        f"def test_x():\n    code_of({{'error_code': {ERR_UNAUTHORIZED!r}}})\n",
        f"def test_x():\n    code_of(frozenset({{{NOT_FOUND!r}}}))\n",
        (
            f"@pytest.mark.parametrize(('code', 'extra'), [({NOT_FOUND!r}, "
            f"{{'translation_key': {SERVICE_NOT_FOUND!r}}})])\n"
            "def test_x(code, extra):\n    code_of(code, **extra)\n"
        ),
        f"def test_x(client: Client):\n    client.send({NOT_FOUND!r})\n",
        f"CASES = [code_of({NOT_FOUND!r})]\n",
        (
            "def test_x():\n"
            "    from ha_mcp.tools.tool_under_test import code_of as local\n"
            f"    local({NOT_FOUND!r})\n"
        ),
        f"def test_x():\n    code_of({ERR_BIND_FAILED!r})\n",
    ],
    ids=[
        "positional",
        "keyword",
        "dict-value",
        "inside-another-call",
        "parametrize-row",
        "typed-parameter",
        "module-table",
        "import-inside-the-test",
        "annotated-core-constant",
    ],
)
def test_core_code_handed_to_ha_mcp_code_is_found(
    repo: Path, capsys: pytest.CaptureFixture[str], test: str
) -> None:
    """tests/AGENTS.md: data handed to HA-MCP's code is got from Core."""
    base = _base(repo, {TOOL: CODES, UNIT_TEST: HEAD})
    _write(repo, {UNIT_TEST: HEAD + test})

    assert "new core-test-data " in _check(repo, base, capsys)


@pytest.mark.parametrize(
    "test",
    [
        f"def test_x():\n    assert code_of(None) == {NOT_FOUND!r}\n",
        "def test_x():\n    code_of('own_code')\n",
        f"def test_x():\n    code_of({{{NOT_FOUND!r}: 5}})\n",
        f"def test_x():\n    json.dumps({{'code': {NOT_FOUND!r}}})\n",
        f"def test_x(client):\n    client.send({NOT_FOUND!r})\n",
        (
            "def test_x():\n    import json as code_of\n"
            f"    code_of.dumps({NOT_FOUND!r})\n"
        ),
        (
            "from homeassistant.components.websocket_api.const import "
            "ERR_NOT_FOUND as code\n\n"
            "@pytest.mark.parametrize('code', [code])\n"
            "def test_x(code):\n    code_of(code)\n"
        ),
    ],
    ids=[
        "expected-value",
        "own-code",
        "dict-key",
        "not-ha-mcp-code",
        "untyped-parameter",
        "name-imported-again-from-elsewhere",
        "cores-own-constant-in-a-row",
    ],
)
def test_what_is_no_core_code_for_ha_mcp_passes(
    repo: Path, capsys: pytest.CaptureFixture[str], test: str
) -> None:
    """An expected value compared with the answer, HA-MCP's own code, a field
    name, a call to other code and Core's own constant are not typed-in Core
    answers."""
    base = _base(repo, {TOOL: CODES, UNIT_TEST: HEAD})
    _write(repo, {UNIT_TEST: HEAD + test})

    assert _check(repo, base, capsys) == ""


@pytest.mark.parametrize(
    "compare",
    [
        f"err.code == {NOT_FOUND!r}",
        f"reply.get('error_code') != {ERR_UNAUTHORIZED!r}",
        f"reply.get('translation_key') == {SERVICE_NOT_FOUND!r}",
        "reply.get('translation_domain') == 'homeassistant'",
    ],
    ids=["code", "error_code", "translation_key", "translation_domain"],
)
def test_routing_on_a_core_error_code_is_found(
    repo: Path, capsys: pytest.CaptureFixture[str], compare: str
) -> None:
    """Core's error codes and translated errors are Core vocabularies too: a
    new branch on one is reviewed like any other."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: f"def f(err, reply):\n    return {compare}\n"})

    assert "new core-value " in _check(repo, base, capsys)
