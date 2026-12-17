"""Native-contract ratchet: no new handwritten copy of a Home Assistant rule.

#2632 moves the tools onto what Home Assistant serves. ``native_contract_scan``
finds the copies a tool keeps by hand (a Core value compared or listed, a
string-list constant, a refusal the server raises itself, prose written into a
result, a Core code a unit test types by hand); ``native_contract_ratchet``
grandfathers the ones already there and fails a new or edited one. Each test
builds a small repository and runs the script's entry point against it, with
Core's vocabularies read from the installed Core.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import homeassistant.components
import pytest
import yaml
from homeassistant.components.http.websocket_api import ERR_BIND_FAILED
from homeassistant.components.websocket_api.const import (
    ERR_NOT_FOUND,
    ERR_UNAUTHORIZED,
)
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


# What each rule finds


@pytest.mark.parametrize(
    ("rule", "source"),
    [
        ("core-value", "def f(entry):\n    return entry.disabled_by is None\n"),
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
    ],
    ids=[
        "is-none",
        "local-collection",
        "constant",
        "annotated-constant",
        "class-constant",
        "validation-error",
        "validation-code-keyword",
        "input-code-qualified",
        "dict",
        "dict-list",
        "assign",
        "extend",
        "dict-call",
        "error-message",
        "joined-text",
        "formatted-text",
        "joined-error-message",
    ],
)
def test_each_kind_of_copy_is_reported_under_its_rule(
    repo: Path, capsys: pytest.CaptureFixture[str], rule: str, source: str
) -> None:
    """A copy that reaches master unreported is never on the to-do list."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: source})

    assert f"new {rule} " in _check(repo, base, capsys)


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
    ],
    ids=["own-literal", "own-single-literal", "dunder-all"],
)
def test_own_words_and_python_lists_are_not_findings(
    repo: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """A parameter of HA-MCP's own values and a module's __all__ hold no rule."""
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


# core-test-data: Core codes typed by hand in the unit tests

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
