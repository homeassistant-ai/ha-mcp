"""Native-contract ratchet: no new handwritten copy of a Home Assistant rule.

#2632 moves the tools onto what Home Assistant serves. ``native_contract_scan``
finds the copies a tool keeps by hand (a Core value compared or listed, a
string-list constant, a refusal the server raises itself, prose written into a
result); ``native_contract_ratchet`` grandfathers the ones already there and
fails a new or edited one. Each test builds a small repository and runs the
script's entry point against it, with Core's vocabularies read from the
installed Core.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntryState,
)
from homeassistant.const import EntityCategory

from .._rule_scan import RULES, scan
from ._ratchet_repo import commit, make_ratchet_repo

SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ratchet = _load("native_contract_ratchet")
TOOL = "src/ha_mcp/tools/tool_under_test.py"
OUTSIDE = "src/ha_mcp/settings_ui/page.py"
VISIBILITY = "src/ha_mcp/visibility/under_test.py"
# Read from Core, so the tests follow Core when its values change.
RETRY = ConfigEntryState.SETUP_RETRY.value
LOADED = ConfigEntryState.LOADED.value
CATEGORIES = (EntityCategory.CONFIG.value, EntityCategory.DIAGNOSTIC.value)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_ratchet_repo(tmp_path, ratchet.BASELINE_NAME)


def _write(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", *files], cwd=repo, check=True)


def _reviewed(repo: Path) -> Any:
    path = repo / ratchet.EXCEPTIONS_NAME
    text = path.read_text("utf-8") if path.is_file() else ""
    return ratchet.Reviewed(text, [])


def _grandfather(repo: Path, files: dict[str, str]) -> None:
    """Write ``files`` and a baseline listing every finding in them that no
    exception keeps."""
    _write(repo, files)
    reviewed = _reviewed(repo)
    sources = {path: text.encode() for path, text in files.items()}
    findings = [f for f in ratchet.scan.scan(sources) if f.key not in reviewed.keys]
    _write(repo, {ratchet.BASELINE_NAME: ratchet.baseline_text(findings, reviewed)})


def _head(repo: Path) -> str:
    return (
        subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True
        )
        .stdout.decode()
        .strip()
    )


def _base(repo: Path, files: dict[str, str]) -> str:
    """Commit ``files`` with every finding in them grandfathered; return the
    commit."""
    _grandfather(repo, files)
    commit(repo)
    return _head(repo)


def _check(repo: Path, base: str, capsys: pytest.CaptureFixture[str]) -> str:
    """Run the pull-request check; return its report, empty when it passed."""
    status = ratchet.main(["--base", base], repo=repo)
    report = capsys.readouterr().err
    assert (status == 0) == (report == ""), report
    return report


def _exceptions(
    repo: Path,
    exceptions: list[dict[str, str]],
    routes: list[dict[str, str]] | None = None,
) -> None:
    _write(
        repo,
        {
            ratchet.EXCEPTIONS_NAME: yaml.safe_dump(
                {"exceptions": exceptions, "frozen_routes": routes or []}
            )
        },
    )


def _kept(expr: str, symbol: str = "f", rule: str = "refusal") -> dict[str, str]:
    return {"path": TOOL, "rule": rule, "symbol": symbol, "expr": expr, "reason": "r"}


# A function that reads a list and leaves the refusal to a helper.
_JUDGED = (
    "async def f(client, kind):\n    known = await client.kinds()\n    {judged}\n"
    "        refuse(kind)\n\n\n"
    "def refuse(kind):\n    raise create_error_response(ErrorCode.RESOURCE_NOT_FOUND, kind)\n"
)
# The same shape, but the verdict is in what was read.
_JUDGED_BY_CORE = (
    "async def f(client, kind):\n    answer = await client.check(kind)\n"
    "    if answer['result'] != 'valid':\n        refuse(kind)\n\n\n"
    "def refuse(kind):\n    raise create_error_response(ErrorCode.RESOURCE_NOT_FOUND, kind)\n"
)


# What each rule finds


@pytest.mark.parametrize(
    ("rule", "source"),
    [
        ("core-value", "def f(entry):\n    return entry.disabled_by is None\n"),
        (
            "core-value",
            (
                "def f(entry, value):\n"
                "    return f\"{value:{'20' if entry.state == 'loaded' else '10'}}\"\n"
            ),
        ),
        ("core-value", f"def f():\n    return {set(CATEGORIES)!r}\n"),
        ("string-list", "X = ('alpha', 'beta')\n"),
        ("string-list", "X: frozenset[str] = frozenset({'alpha', 'beta'})\n"),
        ("string-list", "class C:\n    X = ['alpha', 'beta']\n"),
        ("refusal", "def f():\n    raise create_validation_error('unit')\n"),
        (
            "refusal",
            (
                "def f():\n    raise ToolError(create_error_response("
                "code=ErrorCode.VALIDATION_FAILED, message='x'))\n"
            ),
        ),
        (
            "refusal",
            (
                "def f():\n    return create_error_response("
                "errors.ErrorCode.ENTITY_INVALID_ID, 'bad entity id')\n"
            ),
        ),
        *(
            ("judged-read", _JUDGED.format(judged=judged))
            for judged in (
                "if kind not in known:",
                "if kind != known[0]:",
                "unknown = [k for k in kind if k not in known]\n    if unknown:",
                "if kind not in await client.kinds():",
                "if kind in known:\n        return\n    else:",
            )
        ),
        *(
            (
                "judged-read",
                _JUDGED.format(judged="if kind not in known:").replace(
                    "client.kinds()", f"load({handed})"
                ),
            )
            for handed in ("client", "self._client", "hass", "self.hass")
        ),
        (
            "judged-read",
            (
                "async def f(client, kind):\n    known = await client.kinds()\n"
                "    if kind not in known:\n        raise create_validation_error(kind)\n"
            ),
        ),
        ("result-prose", "def f():\n    return {'error': 'No entry found'}\n"),
        ("result-prose", "def f():\n    return {'warnings': ['not loaded']}\n"),
        ("result-prose", "def f(r):\n    r['note'] = 'Restart to apply'\n"),
        ("result-prose", "def f(r):\n    r['warnings'].extend([f'{r} is off'])\n"),
        ("result-prose", "def f():\n    return dict(error='No entry found')\n"),
        (
            "result-prose",
            (
                "def f():\n    return create_error_response("
                "ErrorCode.SERVICE_CALL_FAILED, 'Backup creation failed')\n"
            ),
        ),
        ("result-prose", "def f(x):\n    return {'warning': 'Only ' + x}\n"),
        ("result-prose", "def f(x):\n    return {'note': 'Read {}'.format(x)}\n"),
        (
            "result-prose",
            (
                "def f(x):\n    return create_error_response("
                "ErrorCode.SERVICE_CALL_FAILED, 'Failed: ' + x)\n"
            ),
        ),
        ("refusal", "def f():\n    raise vol.Invalid('bad unit')\n"),
        ("refusal", "def f():\n    raise ServiceValidationError('bad unit')\n"),
        ("result-prose", "def f():\n    raise ToolError('No entry found')\n"),
        ("result-prose", "def f():\n    raise HomeAssistantError('not loaded')\n"),
        ("result-prose", "def f(c, m):\n    c.send_error(m, 'x', 'not loaded')\n"),
        (
            "result-prose",
            "def f(r):\n    r.setdefault('warnings', []).append('Restart it')\n",
        ),
        ("result-prose", "def f(r):\n    r.setdefault('hint', 'Restart it')\n"),
        ("result-prose", "def f(r):\n    r['error'] += ' Restart it'\n"),
        ("result-prose", "def f(r):\n    r['warnings'] += ['Restart it']\n"),
        ("result-prose", "def f(r):\n    r.update(note='Restart it')\n"),
        ("result-prose", "def f(x):\n    return {'hint': 'Restart' if x else None}\n"),
        ("result-prose", "def f(x):\n    return {'error': x or 'Restart it'}\n"),
        ("result-prose", "def f(x):\n    return {'warnings': x + ['Restart it']}\n"),
        (
            "result-prose",
            "def f(x):\n    return {'warnings': [f'{i} is off' for i in x]}\n",
        ),
        ("result-prose", "def f(x):\n    return {'error': f\"{x or 'not loaded'}\"}\n"),
    ],
    ids=[
        "is-none",
        "format-spec",
        "local-collection",
        "constant",
        "annotated-constant",
        "class-constant",
        "validation-error",
        "validation-code-keyword",
        "input-code-qualified",
        "not-in-read",
        "not-equal-read",
        "listed-first",
        "awaited-in-the-test",
        "refused-in-else",
        "handed-a-client",
        "handed-the-tools-client",
        "handed-hass",
        "handed-the-tools-hass",
        "refused-directly",
        "dict",
        "dict-list",
        "assign",
        "extend",
        "dict-call",
        "error-message",
        "joined-text",
        "formatted-text",
        "joined-error-message",
        "voluptuous-invalid",
        "service-validation-error",
        "tool-error-text",
        "core-error-text",
        "send-error",
        "setdefault-append",
        "setdefault-text",
        "augmented-text",
        "augmented-list",
        "update-keyword",
        "conditional-text",
        "or-text",
        "joined-list",
        "comprehension",
        "text-in-a-formatted-value",
    ],
)
def test_each_kind_of_copy_is_reported_under_its_rule(
    repo: Path, capsys: pytest.CaptureFixture[str], rule: str, source: str
) -> None:
    """A copy that reaches master unreported is never on the to-do list."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: source})

    assert f"new {rule} " in _check(repo, base, capsys)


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


@pytest.mark.parametrize(
    "compare",
    [
        f"{LOADED!r} == entry.state",
        f"entry.get('state') != {RETRY!r}",
        f"entry['state'] not in ({LOADED!r}, {RETRY!r})",
        "'hassio' in components",
        "row['platform'] == 'zwave_js'",
    ],
    ids=["literal-left", "get-noteq", "notin-tuple", "components", "platform"],
)
def test_comparison_with_a_core_value_is_found_in_every_form(
    repo: Path, capsys: pytest.CaptureFixture[str], compare: str
) -> None:
    """The is_hassio copies and their kind would drop off the list unseen."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: f"def f(entry, components, row):\n    return {compare}\n"})

    assert "new core-value " in _check(repo, base, capsys)


def test_core_values_compared_with_another_key_still_count_as_a_list(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tuple of Core values is a copy whatever it is compared with."""
    base = _base(repo, {TOOL: "X = 1\n"})
    sources = (SOURCE_RECONFIGURE, SOURCE_REAUTH)
    _write(repo, {TOOL: f"def f(target):\n    return target.kind in {sources!r}\n"})

    assert "every value is a ConfigEntrySource value" in _check(repo, base, capsys)


def test_word_that_is_not_a_core_value_of_that_key_passes(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """HA-MCP's own words must not count as Core values."""
    base = _base(repo, {TOOL: "def f(entry):\n    return 1\n"})
    _write(
        repo,
        {
            TOOL: "def f(entry):\n    return entry['state'] == 'ha_mcp_word' "
            f"or entry['kind'] == {RETRY!r} or entry['domain'] == 'script'\n"
        },
    )

    assert _check(repo, base, capsys) == ""


def test_parameter_literal_of_core_values_is_found(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tool's Literal is validated and published as its schema: a copy of
    Core's values there drifts like any other."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(
        repo,
        {TOOL: f"def f(category: Literal{list(CATEGORIES)!r}) -> None:\n    pass\n"},
    )

    assert "new core-value " in _check(repo, base, capsys)


def test_single_core_value_literal_is_found(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One Core value in a Literal is as much a copy as two."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: f"def f(state: Literal[{LOADED!r}]) -> None:\n    pass\n"})

    assert "new core-value " in _check(repo, base, capsys)


@pytest.mark.parametrize(
    "source",
    [
        "def f(kind: Literal['alpha', 'beta']) -> None:\n    pass\n",
        "def f(kind: Literal['alpha']) -> None:\n    pass\n",
        "__all__ = ('name_by_user', 'manufacturer')\n",
        _JUDGED_BY_CORE,
        _JUDGED.format(judged="if LIMIT not in known:"),
        _JUDGED.format(judged="if kind in known:").replace(
            "        refuse(kind)", "        client.refuse(kind)"
        ),
        _JUDGED.format(judged="if kind not in known:").replace(
            "client.kinds()", "load(manager)"
        ),
        (
            "def f(parts, a, b):\n"
            "    return {'error': '; '.join(parts), 'message': f'{a}: {b}'}\n"
        ),
    ],
    ids=[
        "own-literal",
        "own-single-literal",
        "dunder-all",
        "cores-verdict",
        "constant",
        "another-objects-method",
        "handed-neither",
        "joined-without-a-word",
    ],
)
def test_own_words_and_python_lists_are_not_findings(
    repo: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """A parameter of HA-MCP's own values, a module's __all__ and a refusal on
    the verdict Core gave hold no rule."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: source})

    assert _check(repo, base, capsys) == ""


def test_core_values_are_scanned_outside_the_tools_but_results_are_not(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Core copy in the visibility code still counts; its own messages do not."""
    base = _base(repo, {VISIBILITY: "X = 1\n", OUTSIDE: "X = 1\n"})
    _write(
        repo,
        {
            VISIBILITY: f"KNOWN = frozenset({set(CATEGORIES)!r})\n",
            OUTSIDE: "def f():\n    return {'error': 'Bad password'}\n",
        },
    )

    report = _check(repo, base, capsys)

    assert VISIBILITY in report and OUTSIDE not in report


def test_every_storage_collection_gives_its_fields() -> None:
    """A collection whose schema Core moved would silently stop counting."""
    fields = ratchet.scan.core_vocabularies().fields

    for domain in ratchet.scan.STORAGE_COLLECTIONS:
        assert fields[f"{domain} storage collection"]


def test_storage_collection_without_its_schema_stops_the_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Core renames a schema the scan reads, it fails instead of
    quietly matching nothing for that collection."""
    monkeypatch.setitem(ratchet.scan.STORAGE_COLLECTIONS, "counter", ("RENAMED",))

    with pytest.raises(RuntimeError, match="counter storage collection"):
        ratchet.scan.core_vocabularies()


# Grandfathered copies


def test_grandfathered_copy_cannot_be_edited(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only removal shrinks the list; an edit is a new copy."""
    base = _base(repo, {TOOL: "def f():\n    return {'error': 'Old text'}\n"})
    _write(repo, {TOOL: "def f():\n    return {'error': 'New text'}\n"})

    assert "new result-prose `{'error': 'New text'}`" in _check(repo, base, capsys)


GRANDFATHERED = [
    f"def f(entry):\n    return entry['state'] == {RETRY!r}\n",
    "FIELDS = ('alpha', 'beta')\n",
    "def f():\n    raise create_validation_error('unit is not convertible')\n",
    "def f():\n    return {'error': 'No enabled Z-Wave JS config entry found'}\n",
]
KINDS = ["core-value", "string-list", "refusal", "result-prose"]


@pytest.mark.parametrize("source", GRANDFATHERED, ids=KINDS)
def test_changed_file_converts_every_copy_listed_for_it(
    repo: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """A rework that touches the file cannot leave a copy behind (#3428)."""
    base = _base(repo, {TOOL: source})
    _write(repo, {TOOL: source + "\n\nY = 2\n"})

    assert "must go" in _check(repo, base, capsys)


@pytest.mark.parametrize("source", GRANDFATHERED, ids=KINDS)
def test_unchanged_file_keeps_its_listed_copies(
    repo: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """The list is worked off file by file; CI does not wait for all of it."""
    base = _base(repo, {TOOL: source, OUTSIDE: "X = 1\n"})
    _write(repo, {OUTSIDE: "X = 2\n"})

    assert _check(repo, base, capsys) == ""


def test_removed_copy_cannot_come_back_before_the_sync(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The base can list a copy a merged pull request removed; until the sync
    drops it, the entry must not let the copy back in."""
    _base(repo, {TOOL: "def f():\n    return {'error': 'Old text'}\n"})
    _write(repo, {TOOL: "X = 1\n"})
    commit(repo)
    removed = _head(repo)
    _write(repo, {TOOL: "def f():\n    return {'error': 'Old text'}\n"})

    report = _check(repo, removed, capsys)
    assert "new result-prose `{'error': 'Old text'}`" in report


def test_hand_added_baseline_entry_fails(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pull request cannot list its own new copy."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _grandfather(repo, {TOOL: "def f():\n    return {'error': 'Mine'}\n"})

    assert "gained" in _check(repo, base, capsys)


def test_extra_copy_of_a_listed_expression_is_new(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A second copy of a grandfathered expression is new code, not code the
    scan newly matches, so --rebaseline is not offered for it."""
    base = _base(repo, {TOOL: "def f():\n    return [{'error': 'x'}]\n"})
    _write(repo, {TOOL: "def f():\n    return [{'error': 'x'}, {'error': 'x'}]\n"})

    report = _check(repo, base, capsys)
    assert "new result-prose" in report and "newly matched" not in report


def test_hand_removed_entry_for_a_remaining_copy_fails(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dropping the entry of a copy that is still there would pass the pull
    request and then fail the commit hook and the sync on master."""
    base = _base(
        repo,
        {
            TOOL: "def f():\n    return {'error': 'Still here'}\n",
            OUTSIDE: "X = 1\n",
        },
    )
    _write(repo, {ratchet.BASELINE_NAME: "{}\n", OUTSIDE: "X = 2\n"})

    assert "still there" in _check(repo, base, capsys)


def test_newly_matched_code_on_master_is_listed_with_rebaseline(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When the scan or Core starts matching code already on master, the pull
    request that changes them lists it instead of converting unrelated code."""
    _write(repo, {TOOL: "def f():\n    return {'error': 'Older text'}\n"})
    commit(repo)  # on master, yet on no list: what a scan or Core change gives
    base = _head(repo)
    _write(repo, {OUTSIDE: "X = 2\n"})
    assert "newly matched" in _check(repo, base, capsys)

    _write(repo, {"uv.lock": "homeassistant 2\n"})
    assert ratchet.main(["--rebaseline"], repo=repo) == 0
    subprocess.run(["git", "add", ratchet.BASELINE_NAME], cwd=repo, check=True)
    capsys.readouterr()

    assert _check(repo, base, capsys) == ""
    assert ratchet.main(["--staged", "--check"], repo=repo) == 0


def test_rebaseline_without_a_scan_or_core_change_fails(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--rebaseline is no way to list a copy the pull request leaves on master."""
    _write(repo, {TOOL: "def f():\n    return {'error': 'Older text'}\n"})
    commit(repo)
    base = _head(repo)
    ratchet.main(["--rebaseline"], repo=repo)
    subprocess.run(["git", "add", ratchet.BASELINE_NAME], cwd=repo, check=True)
    capsys.readouterr()

    assert "gained" in _check(repo, base, capsys)


def test_base_without_a_baseline_says_so_and_takes_the_head_list(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The pull request that adds the check writes the first list."""
    subprocess.run(
        ["git", "rm", "-q", "-f", ratchet.BASELINE_NAME], cwd=repo, check=True
    )
    _write(repo, {OUTSIDE: "X = 1\n"})
    commit(repo)
    base = _head(repo)
    _grandfather(repo, {TOOL: "def f():\n    return {'error': 'Listed'}\n"})

    status = ratchet.main(["--base", base], repo=repo)
    out = capsys.readouterr()

    assert "nothing to compare" in out.out
    assert "must go" in out.err and "Listed" in out.err and status == 1


# Exceptions and frozen routes


def test_exception_keeps_its_exact_expression(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A reviewed policy passes, and the check names it for review."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: "def f():\n    raise create_validation_error('limit')\n"})
    _exceptions(repo, [_kept("create_validation_error('limit')")])

    status = ratchet.main(["--base", base], repo=repo)
    out = capsys.readouterr()

    assert status == 0 and "new exception to review" in out.out


def test_edited_excepted_expression_needs_a_fresh_entry(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The old entry goes stale and the edit is a new copy."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: "def f():\n    raise create_validation_error('limit 2')\n"})
    _exceptions(repo, [_kept("create_validation_error('limit')")])

    report = _check(repo, base, capsys)

    assert "new refusal" in report and "any more" in report


def test_exception_covers_only_its_own_definition(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same text in another function is another copy."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(
        repo,
        {
            TOOL: "def f():\n    raise create_validation_error('limit')\n"
            "def g():\n    raise create_validation_error('limit')\n"
        },
    )
    _exceptions(repo, [_kept("create_validation_error('limit')")])

    report = _check(repo, base, capsys)

    assert "(g): new refusal" in report and "(f)" not in report


def test_sync_drops_a_copy_moved_to_the_exceptions(repo: Path) -> None:
    """A copy reviewed as policy leaves the to-do list instead of sitting on
    both lists."""
    _base(repo, {TOOL: "def f():\n    raise create_validation_error('limit')\n"})
    _exceptions(repo, [_kept("create_validation_error('limit')")])

    assert ratchet.main([], repo=repo) == 0
    assert json.loads((repo / ratchet.BASELINE_NAME).read_text("utf-8")) == {}


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        ({"exceptions": [{**_kept("x"), "rule": "made-up"}]}, "unknown rule"),
        ({"exceptions": [_kept("x"), _kept("x")]}, "repeated"),
        ({"exceptions": [{"path": TOOL, "rule": "refusal"}]}, "needs exactly"),
        ({"exceptions": [{**_kept("x"), "reason": "one\ntwo"}]}, "one line"),
        ({"exceptions": [], "other": []}, "holds only"),
        (
            {"frozen_routes": [{"path": TOOL, "symbol": "<module>", "reason": "r"}]},
            "never a whole file",
        ),
    ],
    ids=["unknown-rule", "repeated", "fields", "multi-line", "extra-key", "whole-file"],
)
def test_malformed_exceptions_are_refused(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    data: dict[str, object],
    problem: str,
) -> None:
    """A malformed entry would silently exempt or fail to exempt a copy."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {ratchet.EXCEPTIONS_NAME: yaml.safe_dump(data)})

    assert problem in _check(repo, base, capsys)


FROZEN = "@no_component_only\ndef legacy():\n    return {'error': 'none'}\n"


def test_frozen_route_keeps_its_copies_through_other_edits(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The no-component routes stay as they are; editing the file does not
    make anyone convert them."""
    base = _base(repo, {TOOL: FROZEN})
    _write(repo, {TOOL: FROZEN + "\n\nY = 2\n"})

    assert _check(repo, base, capsys) == ""
    entry = json.loads((repo / ratchet.BASELINE_NAME).read_text("utf-8"))[TOOL][0]
    assert entry["frozen"] is True


FROZEN_ROUTE = """KNOWN = frozenset({'alpha', 'beta'})
ALL = KNOWN | {"gamma"}


@no_component_only
def legacy(value):
    return value in ALL
"""


@pytest.mark.parametrize(
    ("more", "importer", "frozen"),
    [
        ("", "", True),
        ("\n\ndef live(value):\n    return value in KNOWN\n", "", False),
        ("", "from ha_mcp.tools.tool_under_test import KNOWN\n", False),
        (
            "",
            "from ha_mcp.tools import tool_under_test\nX = tool_under_test.KNOWN\n",
            False,
        ),
    ],
    ids=[
        "read by the route only",
        "also read elsewhere",
        "imported elsewhere",
        "read through its module elsewhere",
    ],
)
def test_a_constant_is_frozen_only_while_the_route_alone_reads_it(
    more: str, importer: str, frozen: bool
) -> None:
    """A frozen route's own list needs no conversion; a live reader of the
    same list does."""
    findings = ratchet.scan.scan(
        {
            TOOL: (FROZEN_ROUTE + more).encode(),
            "src/ha_mcp/tools/tools_y.py": importer.encode(),
        },
    )
    assert {f.frozen for f in findings if f.symbol == "<module>"} == {frozen}


def test_frozen_route_takes_no_new_copy(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Frozen means no new behaviour, so a new copy there fails."""
    base = _base(repo, {TOOL: FROZEN})
    _write(repo, {TOOL: FROZEN + "    raise create_validation_error('new')\n"})

    assert "new refusal" in _check(repo, base, capsys)


def test_listed_route_covers_its_class_methods_and_nothing_beside(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A route names one definition: its methods are frozen, a function whose
    name merely starts the same is not."""
    source = (
        "class Legacy:\n    def m(self):\n        return {'error': 'a'}\n"
        "def Legacy_helper():\n    return {'error': 'b'}\n"
    )
    _exceptions(repo, [], [{"path": TOOL, "symbol": "Legacy", "reason": "r"}])
    base = _base(repo, {TOOL: source})
    _write(repo, {TOOL: source + "\nY = 2\n"})

    report = _check(repo, base, capsys)

    assert "(Legacy.m)" not in report and "(Legacy_helper)" in report


def test_route_without_a_copy_is_stale(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A route kept after its copies are gone would freeze code added later."""
    base = _base(repo, {TOOL: "def legacy():\n    return 1\n"})
    _exceptions(repo, [], [{"path": TOOL, "symbol": "legacy", "reason": "r"}])

    assert "no finding any more" in _check(repo, base, capsys)


# The post-merge sync and the commit hook


def test_sync_drops_a_removed_copy_and_keeps_the_rest(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The to-do list shrinks by what was removed, and the log names it."""
    two = "def f():\n    return {'error': 'a'}\ndef g():\n    return {'error': 'b'}\n"
    _base(repo, {TOOL: two})
    _write(repo, {TOOL: "def f():\n    return {'error': 'a'}\n"})

    assert ratchet.main([], repo=repo) == 0

    listed = json.loads((repo / ratchet.BASELINE_NAME).read_text("utf-8"))[TOOL]
    assert [entry["symbol"] for entry in listed] == ["f"]
    assert "dropped" in capsys.readouterr().out


def test_sync_adds_nothing(repo: Path) -> None:
    """The sync never accepts a new copy onto the list."""
    _base(repo, {TOOL: "def f():\n    return {'error': 'Old'}\n"})
    _write(repo, {TOOL: "def f():\n    return {'error': 'New'}\n"})

    assert ratchet.main([], repo=repo) == 1
    assert json.loads((repo / ratchet.BASELINE_NAME).read_text("utf-8")) == {}


def test_commit_hook_judges_the_staged_change_and_writes_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A staged edit to a file with listed copies fails; an unstaged edit is
    not the commit's, and the hook never rewrites the shared list."""
    _base(
        repo,
        {
            TOOL: "def f():\n    return {'error': 'x'}\n",
            VISIBILITY: f"KNOWN = frozenset({set(CATEGORIES)!r})\n",
        },
    )
    before = (repo / ratchet.BASELINE_NAME).read_bytes()
    # A removed copy: a write would drop its entry, so the bytes would change.
    _write(repo, {VISIBILITY: "KNOWN = 1\n"})
    _write(repo, {TOOL: "def f():\n    return {'error': 'x'}\n\nY = 2\n"})
    (repo / TOOL).write_text(
        "def f():\n    return {'error': 'x'}\n\nY = 2\n"
        "def g():\n    return {'error': 'unstaged'}\n",
        encoding="utf-8",
    )

    status = ratchet.main(["--staged", "--check"], repo=repo)
    report = capsys.readouterr().err

    assert status == 1 and "must go" in report and "unstaged" not in report
    assert (repo / ratchet.BASELINE_NAME).read_bytes() == before


@pytest.mark.parametrize("lockfile", [False, True], ids=["alone", "with-lockfile"])
def test_commit_hook_refuses_an_entry_the_last_commit_did_not_list(
    repo: Path, capsys: pytest.CaptureFixture[str], lockfile: bool
) -> None:
    """A staged entry for a new copy in a frozen route grandfathers nothing,
    also beside a staged Core change: the hook judges as CI does."""
    _base(repo, {TOOL: FROZEN})
    _grandfather(repo, {TOOL: FROZEN + "    raise create_validation_error('new')\n"})
    if lockfile:
        _write(repo, {"uv.lock": "homeassistant 2\n"})

    assert ratchet.main(["--staged", "--check"], repo=repo) == 1
    assert "gained" in capsys.readouterr().err


def test_commit_hook_refuses_a_removed_frozen_copy_back_before_the_sync(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A frozen copy removed in an earlier commit stays listed until the sync,
    but that entry does not let it come back."""
    _base(repo, {TOOL: FROZEN})
    _write(repo, {TOOL: "@no_component_only\ndef legacy():\n    return None\n"})
    commit(repo)
    _write(repo, {TOOL: FROZEN})

    assert ratchet.main(["--staged", "--check"], repo=repo) == 1
    assert "new result-prose" in capsys.readouterr().err


def test_rebaseline_refuses_check(repo: Path) -> None:
    """--check promises no write, which --rebaseline cannot keep."""
    _write(repo, {TOOL: "def f():\n    return {'error': 'x'}\n"})
    before = (repo / ratchet.BASELINE_NAME).read_bytes()

    with pytest.raises(SystemExit):
        ratchet.main(["--rebaseline", "--check"], repo=repo)
    assert (repo / ratchet.BASELINE_NAME).read_bytes() == before


def test_malformed_baseline_names_the_file(repo: Path) -> None:
    """A hand-edited baseline fails with its file named, not a bare KeyError."""
    _write(repo, {ratchet.BASELINE_NAME: json.dumps({TOOL: [{"symbol": "f"}]})})

    with pytest.raises(ValueError, match=r"native_contract_baseline\.json"):
        ratchet.main(["--check"], repo=repo)


# The ast-grep rule against voluptuous in the server


@pytest.mark.parametrize(
    ("source", "refused"),
    [
        ("import voluptuous as vol\n", True),
        ("from probatio import Schema\n", True),
        ("import voluptuous.humanize\n", True),
        ("import voluptuous_serialize\n", False),
    ],
    ids=["voluptuous", "probatio", "submodule", "serializer"],
)
def test_server_voluptuous_rule_refuses_only_validator_imports(
    tmp_path: Path, source: str, refused: bool
) -> None:
    """A schema in the server copies a validator Core already runs."""
    sample = tmp_path / "src" / "ha_mcp" / "tools" / "sample.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(source, encoding="utf-8")
    vendored = tmp_path / "src" / "ha_mcp" / "_vendor" / "sample.py"
    vendored.parent.mkdir(parents=True)
    vendored.write_text("import voluptuous\n", encoding="utf-8")

    hits = scan(RULES / "no-server-voluptuous.yml", tmp_path, "src")

    assert {hit["file"] for hit in hits} == (
        {"src/ha_mcp/tools/sample.py"} if refused else set()
    )
