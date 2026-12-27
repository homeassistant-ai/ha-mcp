"""Tests that tool source code follows documentation conventions.

Legacy tag detection ensures tools use native FastMCP tags parameter.
Sync enforcement (tools.json ↔ source) is handled by the post-merge
sync-tool-docs.yml workflow rather than a PR-time unit test, because
PRs that pass CI can go stale when other tool PRs merge first.
"""

import ast
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.parent.parent.parent

# The generator is a script, not a package module — same import route the
# locale-parity checks use.
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import extract_tools  # noqa: E402
import tool_count_sites  # noqa: E402

TOOLS_JSON = REPO_ROOT / "site" / "src" / "data" / "tools.json"


def _tools() -> list[dict]:
    """The generated tool catalog every count in the repo is measured against."""
    return json.loads(TOOLS_JSON.read_text(encoding="utf-8"))


class TestToolDocsSync:
    """Tool source code must follow documentation conventions."""

    def test_no_legacy_tags_in_annotations(self):
        """Tags should be native FastMCP parameter, not inside annotations dict."""
        tools_dir = REPO_ROOT / "src" / "ha_mcp" / "tools"
        files = list(tools_dir.glob("tools_*.py")) + [tools_dir / "backup.py"]
        legacy: list[str] = []

        for f in sorted(files):
            if not f.exists():
                continue
            content = f.read_text(encoding="utf-8")
            legacy.extend(
                f"{f.name}:{match.start()}"
                for match in re.finditer(r'"tags"\s*:', content)
            )

        assert not legacy, (
            f'Found legacy "tags" inside annotations dict in {len(legacy)} location(s):\n'
            + "\n".join(f"  - {loc}" for loc in legacy)
            + "\n\nUse tags={'Category'} as a direct @mcp.tool() parameter instead."
        )

    def test_docs_has_sync_markers(self) -> None:
        """DOCS.md must contain auto-sync markers for extract_tools.py."""
        docs_path = REPO_ROOT / "homeassistant-addon" / "DOCS.md"
        assert docs_path.exists(), "homeassistant-addon/DOCS.md not found"
        docs = docs_path.read_text(encoding="utf-8")
        assert "<!-- ADDON_TOOLS_START -->" in docs, (
            "DOCS.md is missing <!-- ADDON_TOOLS_START --> marker. "
            "Run 'python scripts/extract_tools.py' to regenerate."
        )
        assert "<!-- ADDON_TOOLS_END -->" in docs, (
            "DOCS.md is missing <!-- ADDON_TOOLS_END --> marker. "
            "Run 'python scripts/extract_tools.py' to regenerate."
        )

    def test_docs_section_contains_all_tools(self) -> None:
        """Auto-generated DOCS.md section must list all tools from tools.json."""

        tools_json = TOOLS_JSON
        docs_path = REPO_ROOT / "homeassistant-addon" / "DOCS.md"

        tools = json.loads(tools_json.read_text(encoding="utf-8"))
        real_names = {t["name"] for t in tools}

        docs = docs_path.read_text(encoding="utf-8")
        section = re.search(
            r"<!-- ADDON_TOOLS_START -->.*?<!-- ADDON_TOOLS_END -->",
            docs,
            re.DOTALL,
        )
        assert section is not None, "Sync markers not found in DOCS.md"

        # Pattern targets "- `ha_xxx`" at line start (re.MULTILINE).
        # Assumes tool entries are never indented; update regex if format changes.
        section_tools = set(
            re.findall(r"^- `(ha_[a-z0-9_]+)`", section.group(0), re.MULTILINE)
        )
        missing = real_names - section_tools
        assert not missing, (
            f"Tools missing from DOCS.md auto-generated section ({len(missing)}): "
            + ", ".join(sorted(missing))
            + "\nRun 'python scripts/extract_tools.py' to regenerate."
        )

        extra = section_tools - real_names
        assert not extra, (
            f"Ghost tools found in DOCS.md auto-generated section ({len(extra)}): "
            + ", ".join(sorted(extra))
            + "\nRun 'python scripts/extract_tools.py' to regenerate."
        )

    def test_about_section_tool_count_synced(self) -> None:
        """Tool count in About section must match the actual tool registry."""
        tools = _tools()
        docs = (REPO_ROOT / "homeassistant-addon" / "DOCS.md").read_text(
            encoding="utf-8"
        )
        for expected in [
            f"provides {len(tools)}+ tools",
            f"catalog (~{len(tools)} tools",
        ]:
            assert expected in docs, (
                f"Tool count {expected!r} is stale in DOCS.md. "
                "Run 'python scripts/extract_tools.py' to regenerate."
            )

    def test_every_generated_file_is_what_the_catalog_gives(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A count typed by hand went stale on master the moment a tool was
        added (#3525): the generator writes each one, so the sync that updates
        tools.json updates them with it.

        The minimum version is the one the README states, not ``hacs.json``:
        a pull request that raises it passes, and the sync writes the docs."""
        stated_minimum = re.search(
            tool_count_sites.MINIMUM_SITES["README.md"][0],
            extract_tools.README_PATH.read_text(encoding="utf-8"),
        )
        assert stated_minimum is not None
        monkeypatch.setattr(
            tool_count_sites, "minimum_home_assistant", stated_minimum.group
        )
        written = extract_tools.generated_files(_tools())
        for path, content in written.items():
            assert path.read_text(encoding="utf-8") == content, (
                f"{path.relative_to(REPO_ROOT).as_posix()}: run "
                "'python scripts/extract_tools.py' to regenerate."
            )
        stated = {REPO_ROOT / relative for relative in tool_count_sites.COUNT_SITES}
        stated |= {REPO_ROOT / path for path in tool_count_sites.MINIMUM_SITES}
        assert stated | {extract_tools.README_PATH} <= written.keys()

    def test_one_more_tool_changes_every_stated_count(self) -> None:
        count = len(_tools())
        for relative in tool_count_sites.COUNT_SITES:
            text = (REPO_ROOT / relative).read_text(encoding="utf-8")
            grown = tool_count_sites.update_counts(count + 1, relative, content=text)
            assert grown != text, relative
            back = tool_count_sites.update_counts(count, relative, content=grown)
            assert back == text

    @pytest.mark.parametrize("new", ["2099.1.2", "2099.1.0b0"])
    def test_a_new_minimum_changes_every_place_the_docs_state_it(
        self, monkeypatch: pytest.MonkeyPatch, new: str
    ) -> None:
        old = tool_count_sites.minimum_home_assistant()
        tools = [*_tools(), {**_tools()[0], "name": "ha_one_more"}]
        before = extract_tools.generated_files(tools)
        monkeypatch.setattr(tool_count_sites, "minimum_home_assistant", lambda: new)
        written = extract_tools.generated_files(tools)
        # README and FAQ also state the tool count; one write must keep the other.
        assert "`ha_one_more`" in written[extract_tools.README_PATH]
        assert f"{len(tools)} comprehensive" in written[REPO_ROOT / "docs/FAQ.md"]
        for relative, patterns in tool_count_sites.MINIMUM_SITES.items():
            path = REPO_ROOT / relative
            assert written[path].count(new) == len(patterns), relative
            assert f"Home Assistant {old}" not in written[path], relative
            back = tool_count_sites.update_minimum(old, relative, content=written[path])
            assert back == before[path], relative

    def test_the_site_types_no_minimum_version(self) -> None:
        """Its pages read ``hacs.json``; a typed copy went stale there before."""
        typed = [
            f"{path.relative_to(REPO_ROOT).as_posix()}: {match}"
            for path in (REPO_ROOT / "site" / "src").rglob("*")
            if path.suffix in {".astro", ".js", ".ts"}
            for match in re.findall(
                r"Home Assistant \d{4}\.[\w.]+ or newer",
                path.read_text(encoding="utf-8"),
            )
        ]
        assert not typed, typed


class TestExtractToolsScriptRobustness:
    """Structural guards on scripts/extract_tools.py itself.

    Two review rounds fixed the same missing-``encoding`` defect in this file,
    one of them on the destructive write. Every call is correct today and
    nothing kept the next one honest, so the rule is asserted over the source
    rather than re-checked by hand.
    """

    SCRIPT = REPO_ROOT / "scripts" / "extract_tools.py"

    def test_every_file_read_and_write_declares_an_encoding(self) -> None:
        """No ``read_text``/``write_text``/``open`` may inherit the locale.

        Without ``encoding``, Python uses the platform default, so the script
        reads and writes the tool catalogs — which carry non-ASCII by design
        (``generate_tools_json`` emits ``ensure_ascii=False``) — in whatever
        the runner's locale happens to be.
        """
        tree = ast.parse(self.SCRIPT.read_text(encoding="utf-8"))
        checked = 0
        offenders = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", None)
            )
            if name not in {"read_text", "write_text", "open"}:
                continue
            checked += 1
            if not any(kw.arg == "encoding" for kw in node.keywords):
                offenders.append(f"{name}() at line {node.lineno}")

        # Count parity: a parse that stopped finding calls would otherwise
        # report "no offenders" and read as a pass.
        assert checked >= 6, (
            f"only {checked} file-IO calls found in {self.SCRIPT.name} — the "
            "check below would pass by inspecting almost nothing"
        )
        assert not offenders, (
            f"{self.SCRIPT.name} has {len(offenders)} file-IO call(s) without "
            f"an explicit encoding: {offenders}. Pass encoding='utf-8'."
        )

    def test_readme_table_between_the_markers_is_regenerated(self) -> None:
        start, end = extract_tools.README_START_MARKER, extract_tools.README_END_MARKER
        stale = f"<details>\n{start}\nSTALE_ROW\n{end}\n</details>\n"
        tools = [{"name": "ha_example", "tags": ["Search"]}]
        regenerated = extract_tools.update_readme(tools, content=stale)
        assert "STALE_ROW" not in regenerated
        assert "`ha_example`" in regenerated
        # The markers survive, so the next run can regenerate the table again.
        assert extract_tools.update_readme(tools, content=regenerated) == regenerated

    def test_lost_readme_markers_fail_instead_of_reporting_in_sync(self) -> None:
        """A README whose markers are gone must not compare equal to itself.

        Returning the content unchanged made ``--check`` print "All files in
        sync" right after printing the warning that it could not find the
        markers — the verification path passing on its own failure.
        """
        with pytest.raises(ValueError, match="tool-table markers"):
            extract_tools.update_readme([], content="# README\n\nNo markers here.\n")

    def test_readme_markers_outside_details_fail(self) -> None:
        """Markers present but not directly inside ``<details>`` cannot be
        regenerated in place either; ``--check`` must not report them in sync."""
        start, end = extract_tools.README_START_MARKER, extract_tools.README_END_MARKER
        with pytest.raises(ValueError, match="directly inside a <details>"):
            extract_tools.update_readme([], content=f"{start}\nSTALE_ROW\n{end}\n")

    def test_a_count_whose_sentence_is_gone_fails_instead_of_staying_stale(
        self,
    ) -> None:
        with pytest.raises(ValueError, match="comprehensive tools"):
            tool_count_sites.update_counts(1, "docs/FAQ.md", content="# FAQ\n")
        with pytest.raises(ValueError, match="recommended, Home Assistant"):
            tool_count_sites.update_minimum("1.0", "docs/FAQ.md", content="# FAQ\n")

    def test_a_generated_file_that_is_gone_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        gone = REPO_ROOT / "no-such-file.md"
        monkeypatch.setattr(extract_tools, "generated_files", lambda tools: {gone: ""})
        assert extract_tools.check_sync([]) is False
        assert f"MISSING: {gone}" in capsys.readouterr().err

    def test_lost_docs_markers_raise_rather_than_exit(self) -> None:
        """The sibling failure, reported the same way.

        A library function that calls ``sys.exit`` hands its caller a bare
        SystemExit to report instead of a named cause.
        """
        with pytest.raises(ValueError, match="sync markers"):
            extract_tools.update_docs([], content="# DOCS\n\nNo markers here.\n")
