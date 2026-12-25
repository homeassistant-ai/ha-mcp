"""The native-contract check's ``frontend-internals`` rule: component code
tied to the inside of the installed frontend is reported."""

from __future__ import annotations

from pathlib import Path

import pytest

from ._native_contract_repo import TOOL
from ._native_contract_repo import base as _base
from ._native_contract_repo import check as _check
from ._native_contract_repo import repo as repo
from ._native_contract_repo import write as _write

_COMPONENT = "custom_components/ha_mcp_tools/page_under_test.py"


@pytest.mark.parametrize(
    "source",
    [
        "X = 'function f(page) { return page._rows(); }'\n",
        "X = f'{a}=>{b}._rows'\n",
        "import re\nX = re.compile(r'const a=this\\._rows')\n",
        "def f(page):\n    return page.load('__page.shadowRoot._rows')\n",
        "X = 'function f(page) { return page?._rows; }'\n",
        "def f(page, root):\n    return page.load(f'{root}._rows')\n",
        "def f(page):\n    return page.load(script='__page.shadowRoot._rows')\n",
        "X = '__page.shadowRoot._rows'\ndef f(page):\n    return page.load(X)\n",
        "X: str = '__page.shadowRoot._rows'\ndef f(page):\n    return page.load(X)\n",
        (
            "X = '__page.shadowRoot._rows'\n"
            "def f(page):\n    return page.load(X)\n"
            "X = 'ok'\n"
        ),
        (
            "def f(page):\n"
            "    script = '__page.shadowRoot._rows'\n"
            "    return page.load(script)\n"
        ),
        (
            "def f(page, script):\n"
            "    script = '__page.shadowRoot._rows'\n"
            "    return page.load(script)\n"
        ),
        "def f(page):\n    return page.load('__page ._rows')\n",
        "def f(page):\n    return page.load('__page. _rows')\n",
        (
            "def f(page):\n"
            "    class Scripts:\n"
            "        script = '__page._rows'\n"
            "        page.load(script)\n"
        ),
        (
            "def init():\n"
            "    global SCRIPT\n"
            "    SCRIPT = '__page.shadowRoot._rows'\n"
            "def f(page):\n    return page.load(SCRIPT)\n"
        ),
        (
            "def outer(page):\n"
            "    script = 'ok'\n"
            "    def init():\n"
            "        nonlocal script\n"
            "        script = '__page.shadowRoot._rows'\n"
            "    init()\n"
            "    return page.load(script)\n"
        ),
        "def f(page):\n    return page.load('__page.' + '_rows')\n",
        (
            "def f(page):\n"
            "    return page.load('function f() { return __page.' + '_rows; }')\n"
        ),
        (
            "script = '__page._rows'\n"
            "def f(page):\n"
            "    unused = [None for script in []]\n"
            "    return page.load(script)\n"
        ),
        (
            "def f(page):\n"
            "    script = '__page.'\n"
            "    script += '_rows'\n"
            "    return page.load(script)\n"
        ),
        (
            "def outer(page):\n"
            "    script = 'ok'\n"
            "    def middle():\n"
            "        def init():\n"
            "            nonlocal script\n"
            "            script = '__page.shadowRoot._rows'\n"
            "        init()\n"
            "    middle()\n"
            "    return page.load(script)\n"
        ),
        (
            "script = '__page._rows'\n"
            "def f(page):\n"
            "    return [None for script in [page.load(script)]]\n"
        ),
        (
            "script = '__page._rows'\n"
            "def f(page):\n"
            "    def g(script=page.load(script)):\n"
            "        return script\n"
            "    return g\n"
        ),
        (
            "def f(page, public):\n"
            "    script = '__page.'\n"
            "    if public:\n"
            "        script += 'public'\n"
            "    script += '_rows'\n"
            "    return page.load(script)\n"
        ),
        "def f(build):\n    return build.module_body('1')\n",
        "def f(build):\n    return build.export_where('1', lambda c: 'x' in c)\n",
        "def f(build):\n    return build.export_definitions('1')\n",
        "def f(build):\n    return build.run_expression('1', 'e=>e')\n",
    ],
    ids=[
        "script",
        "f-string",
        "regex",
        "unmarked-script",
        "optional-chaining",
        "unmarked-f-string",
        "keyword-script",
        "named-script",
        "annotated-script",
        "script-named-again",
        "local-script",
        "local-script-over-parameter",
        "space-before-dot",
        "space-after-dot",
        "class-body-script",
        "global-script",
        "nonlocal-script",
        "joined-script",
        "joined-marked-script",
        "comprehension-name-is-its-own",
        "added-to-script",
        "nonlocal-through-a-function",
        "comprehensions-first-iterable",
        "default-value",
        "added-to-in-a-branch",
        "source",
        "snippet",
        "definitions",
        "expression",
    ],
)
def test_code_tied_to_the_frontends_inside_is_reported(
    repo: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """The next frontend release breaks it, and only then would anyone see."""
    base = _base(repo, {_COMPONENT: "X = 1\n"})
    _write(repo, {_COMPONENT: source})

    assert "new frontend-internals " in _check(repo, base, capsys)


@pytest.mark.parametrize(
    "source",
    [
        (
            "script = '__page.shadowRoot._rows'\n"
            "def f(page, script):\n    return page.load(script)\n"
        ),
        (
            "def a():\n    script = '__page.shadowRoot._rows'\n    return script\n"
            "def b(page):\n    script = 'ok'\n    return page.load(script)\n"
        ),
        (
            "script = '__page._rows'\n"
            "def f(page):\n    script = '__page.rows'\n    return page.load(script)\n"
        ),
        (
            "script = '__page._rows'\n"
            "def f(page, build):\n    script = build()\n    return page.load(script)\n"
        ),
        (
            "script = '__page._rows'\n"
            "def f(page, scripts):\n"
            "    for script in scripts:\n        page.load(script)\n"
        ),
        "def f(page, name):\n    return page.load('page.' + name + '_rows')\n",
        (
            "class Scripts:\n"
            "    script = '__page._rows'\n"
            "    def f(self, page):\n        return page.load(script)\n"
        ),
        (
            "script = '__page.shadowRoot._rows'\n"
            "def f(page):\n    return lambda script: page.load(script)\n"
        ),
        (
            "script = '__page._rows'\n"
            "def f(page, scripts):\n"
            "    return [page.load(script) for script in scripts]\n"
        ),
        (
            "script = 'ok'\n"
            "def outer(page):\n"
            "    script = '__page._rows'\n"
            "    def inner():\n"
            "        global script\n"
            "        return page.load(script)\n"
            "    return inner, script\n"
        ),
        (
            "def f(page):\n"
            "    script = '__page.'\n"
            "    script += 'public'\n"
            "    script += '_rows'\n"
            "    return page.load(script)\n"
        ),
    ],
    ids=[
        "parameter",
        "another-functions-script",
        "local-over-module",
        "local-value-over-module",
        "loop-name-over-module",
        "joined-with-a-value",
        "class-name-in-a-method",
        "lambda-parameter",
        "comprehension-name",
        "global-read-past-a-local",
        "added-to-twice",
    ],
)
def test_a_script_name_is_read_where_the_call_binds_it(
    repo: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """A parameter is its caller's, and another function's name is not this
    one's."""
    base = _base(repo, {_COMPONENT: "X = 1\n"})
    _write(repo, {_COMPONENT: source})

    assert _check(repo, base, capsys) == ""


def test_the_frontends_public_side_is_not_reported(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Public members, our own names, a docstring and the server's private
    attributes; the rule reads only the component."""
    base = _base(repo, {_COMPONENT: "X = 1\n", TOOL: "X = 1\n"})
    _write(
        repo,
        {
            _COMPONENT: '"""The page => this._rows is private."""\n'
            "X = 'function f(page) { page.hass = __hass; return page.rows; }'\n"
            "def f(self, build):\n    return self._page, build.run_export('1', 'n')\n",
            TOOL: "def f(build):\n    return build.module_body('1')\n",
        },
    )

    assert _check(repo, base, capsys) == ""
