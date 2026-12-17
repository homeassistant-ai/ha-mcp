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
# HA-MCP code whose parameters name the slots a code fills.
CODES = (
    "def code_of(code, *, translation_key=None):\n    return code\n\n"
    "def handle(reply):\n    return reply\n\n"
    "class Timeout(Exception):\n    pass\n"
)
HEAD = "import pytest\nfrom ha_mcp.tools.tool_under_test import Timeout, code_of, handle\n\n"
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
        f"def test_x():\n    handle({{'error_code': {ERR_UNAUTHORIZED!r}}})\n",
        (
            f"@pytest.mark.parametrize(('code', 'extra'), [({NOT_FOUND!r}, "
            f"{{'translation_key': {SERVICE_NOT_FOUND!r}}})])\n"
            "def test_x(code, extra):\n    code_of(code, **extra)\n"
        ),
    ],
    ids=["positional", "keyword", "dict-key", "parametrize-row"],
)
def test_core_code_typed_into_a_code_slot_is_found(
    repo: Path, capsys: pytest.CaptureFixture[str], test: str
) -> None:
    """tests/AGENTS.md: data handed to HA-MCP's code is got from Core."""
    base = _base(repo, {TOOL: CODES, UNIT_TEST: HEAD})
    _write(repo, {UNIT_TEST: HEAD + test})

    assert "new core-test-data " in _check(repo, base, capsys)


@pytest.mark.parametrize(
    "test",
    [
        "def test_x():\n    raise Timeout('timeout')\n",
        "def test_x():\n    handle(**{'timeout': 1})\n",
        "def test_x():\n    code_of('own_code')\n",
        f"def test_x():\n    json.dumps({{'code': {NOT_FOUND!r}}})\n",
        f"def test_x():\n    raise Timeout(str({{'code': {NOT_FOUND!r}}}))\n",
    ],
    ids=[
        "exception-message",
        "option-name",
        "own-code",
        "not-ha-mcp-code",
        "text-made-of-a-dict",
    ],
)
def test_words_outside_a_code_slot_are_not_test_data(
    repo: Path, capsys: pytest.CaptureFixture[str], test: str
) -> None:
    """A message, an option name, HA-MCP's own code and a call to code that is
    not HA-MCP's hold no Core code for HA-MCP."""
    base = _base(repo, {TOOL: CODES, UNIT_TEST: HEAD})
    _write(repo, {UNIT_TEST: HEAD + test})

    assert _check(repo, base, capsys) == ""


def test_a_call_in_a_module_table_is_checked_too(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Storing the call in a table the tests read does not hide its code."""
    base = _base(repo, {TOOL: CODES, UNIT_TEST: HEAD})
    _write(repo, {UNIT_TEST: HEAD + f"CASES = [code_of({NOT_FOUND!r})]\n"})

    assert "new core-test-data " in _check(repo, base, capsys)


def test_a_helper_imported_inside_the_test_is_checked_too(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _base(repo, {TOOL: CODES, UNIT_TEST: "X = 1\n"})
    _write(
        repo,
        {
            UNIT_TEST: (
                "def test_x():\n"
                "    from ha_mcp.tools.tool_under_test import code_of\n"
                f"    code_of({NOT_FOUND!r})\n"
            )
        },
    )

    assert "new core-test-data " in _check(repo, base, capsys)


def test_an_import_inside_a_nested_function_stays_there(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A nested function's import does not rebind the name in the test."""
    other = "src/ha_mcp/tools/other_under_test.py"
    files = {TOOL: CODES, other: "def handle(code):\n    return code\n"}
    base = _base(repo, {**files, UNIT_TEST: HEAD})
    test = (
        "def test_x():\n"
        "    def unused():\n"
        "        from ha_mcp.tools.other_under_test import handle\n"
        f"    handle({NOT_FOUND!r})\n"
    )
    _write(repo, {UNIT_TEST: HEAD + test})

    assert _check(repo, base, capsys) == ""


def test_a_slot_is_read_from_the_function_the_test_imports(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another module's function of the same name names no slot of this one."""
    other = "src/ha_mcp/tools/other_under_test.py"
    files = {TOOL: CODES, other: "def handle(code):\n    return code\n"}
    base = _base(repo, {**files, UNIT_TEST: HEAD})
    _write(repo, {UNIT_TEST: HEAD + f"def test_x():\n    handle({NOT_FOUND!r})\n"})

    assert _check(repo, base, capsys) == ""


def test_a_method_of_the_same_name_names_no_slot_of_the_function(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``Other.code_of(self, message)`` beside ``code_of(code)`` in one module
    does not hide the function's slot."""
    codes = CODES + "\n\nclass Other:\n    def code_of(self, message):\n        pass\n"
    base = _base(repo, {TOOL: codes, UNIT_TEST: HEAD})
    _write(repo, {UNIT_TEST: HEAD + f"def test_x():\n    code_of({NOT_FOUND!r})\n"})

    assert "new core-test-data " in _check(repo, base, capsys)


def test_calling_a_returned_object_reads_its_call_method(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``Formatter()(...)`` fills ``__call__``'s parameters, not the
    constructor's; ``Formatter(...)`` fills the constructor's."""
    formatter = (
        "class Formatter:\n"
        "    def __init__(self, code=None):\n        pass\n\n"
        "    def __call__(self, message):\n        return message\n"
    )
    head = "from ha_mcp.tools.tool_under_test import Formatter\n\n"
    base = _base(repo, {TOOL: formatter, UNIT_TEST: head})
    _write(repo, {UNIT_TEST: head + f"def test_x():\n    Formatter()({NOT_FOUND!r})\n"})
    assert _check(repo, base, capsys) == ""

    _write(repo, {UNIT_TEST: head + f"def test_x():\n    Formatter({NOT_FOUND!r})\n"})
    assert "new core-test-data " in _check(repo, base, capsys)


def test_a_callable_returned_by_a_call_method_is_unknown(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``Formatter()()(...)`` calls what ``__call__`` returned, whose
    parameters the scan cannot see."""
    formatter = (
        "class Formatter:\n"
        "    def __init__(self, message=None):\n        pass\n\n"
        "    def __call__(self, code=None):\n"
        "        return lambda message: message\n"
    )
    head = "from ha_mcp.tools.tool_under_test import Formatter\n\n"
    base = _base(repo, {TOOL: formatter, UNIT_TEST: head})
    test = f"def test_x():\n    Formatter()()({NOT_FOUND!r})\n"
    _write(repo, {UNIT_TEST: head + test})

    assert _check(repo, base, capsys) == ""


def test_a_function_defined_in_a_block_names_its_slot(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A definition under ``if`` or ``try`` is HA-MCP's function all the same."""
    guarded = "try:\n    pass\nexcept ImportError:\n    pass\nif True:\n"
    guarded += "    def code_of(code):\n        return code\n"
    head = "from ha_mcp.tools.tool_under_test import code_of\n\n"
    base = _base(repo, {TOOL: guarded, UNIT_TEST: head})
    _write(repo, {UNIT_TEST: head + f"def test_x():\n    code_of({NOT_FOUND!r})\n"})

    assert "new core-test-data " in _check(repo, base, capsys)


def test_a_call_through_the_full_module_path_finds_its_function(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ha_mcp.tools.a.handle(...)`` is ``a``'s ``handle``, not any
    ``handle``."""
    other = "src/ha_mcp/tools/other_under_test.py"
    files = {TOOL: CODES, other: "def handle(code):\n    return code\n"}
    base = _base(repo, {**files, UNIT_TEST: "X = 1\n"})
    test = (
        "import ha_mcp.tools.other_under_test\n\n"
        "def test_x():\n"
        f"    ha_mcp.tools.other_under_test.handle({NOT_FOUND!r})\n"
    )
    _write(repo, {UNIT_TEST: test})

    assert "new core-test-data " in _check(repo, base, capsys)


def test_a_parametrize_row_naming_its_own_argument_ends(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row that holds Core's own constant under the argument's name is no
    loop and no typed code."""
    base = _base(repo, {TOOL: CODES, UNIT_TEST: HEAD})
    test = (
        "from homeassistant.components.websocket_api.const import "
        "ERR_NOT_FOUND as code\n\n"
        "@pytest.mark.parametrize('code', [code])\n"
        "def test_x(code):\n    code_of(code)\n"
    )
    _write(repo, {UNIT_TEST: HEAD + test})

    assert _check(repo, base, capsys) == ""


def test_an_annotated_core_error_code_is_in_the_vocabulary(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ERR_BIND_FAILED: Final = ...`` is a code like an unannotated one."""
    base = _base(repo, {TOOL: CODES, UNIT_TEST: HEAD})
    _write(
        repo,
        {UNIT_TEST: HEAD + f"def test_x():\n    code_of({ERR_BIND_FAILED!r})\n"},
    )

    assert "new core-test-data " in _check(repo, base, capsys)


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
