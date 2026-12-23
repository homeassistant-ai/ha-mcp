"""The settings page as it is served: markup, inline script and stylesheet.

The script and stylesheet ship as files beside the page and are injected
inline; these tests compare the served page with the shipped files.
The viewport regression drives real Chromium; install it once before the
local run with ``uv run playwright install chromium``.
"""

from __future__ import annotations

import json
import re
from importlib.resources import files

import pytest
from playwright.sync_api import sync_playwright

from ha_mcp.settings_ui import MANDATORY_TOOLS, render_settings_html
from ha_mcp.transforms import DEFAULT_PINNED_TOOLS

from ._settings_ui_app import settings_world as settings_world

_SHIPPED = files("ha_mcp.settings_ui")
_PANELS = (
    "tools",
    "server",
    "backups",
    "tool-security-policies",
    "entity-visibility",
    "accessibility",
)
_PER_REQUEST_TOKENS = (
    "__HA_MCP_THEME_PREFS__",
    "__HA_MCP_I18N__",
    "__HA_MCP_LANG__",
    "__HA_MCP_DIR__",
)


@pytest.fixture
def page() -> str:
    return render_settings_html()


def _shipped_script() -> str:
    parts = sorted(
        (p for p in (_SHIPPED / "settings_js").iterdir() if p.name.endswith(".js")),
        key=lambda p: p.name,
    )
    return "".join(part.read_text(encoding="utf-8") for part in parts)


def _shipped_stylesheet() -> str:
    return (_SHIPPED / "settings.css").read_text(encoding="utf-8")


def _tag_at(page: str, element_id: str) -> str:
    start = page.find(f'id="{element_id}"')
    assert start != -1, f"{element_id} is missing"
    return page[start : start + 140]


def test_the_browser_is_not_sent_for_a_favicon(page: str) -> None:
    """The page carries an empty icon so the browser never asks for /favicon.ico."""
    assert '<link rel="icon" href="data:,">' in page


class TestAccessibility:
    """#1596: skip link, main landmark, ARIA tablist and live status regions."""

    def test_a_skip_link_leads_to_the_one_main_landmark(self, page: str) -> None:
        assert re.search(r"""<a\s+[^>]*href=["']#main-content["']""", page)
        assert (
            len(re.findall(r"""<main\s+[^>]*id=["']main-content["'][^>]*>""", page))
            == 1
        )
        assert page.count("</main>") == 1

    def test_every_panel_has_a_tab_and_one_tab_is_selected(self, page: str) -> None:
        assert 'role="tablist"' in page
        assert page.count('role="tab"') == len(_PANELS)
        assert page.count('role="tabpanel"') == len(_PANELS)
        assert page.count('aria-selected="true"') == 1
        for name in _PANELS:
            assert f'id="tab-{name}"' in page
            assert f'aria-controls="panel-{name}"' in page
            assert f'aria-labelledby="tab-{name}"' in page

    def test_save_progress_is_announced_politely(self, page: str) -> None:
        for span_id in ("status", "backupConfigStatus", "policy-global-save-status"):
            tag = _tag_at(page, span_id)
            assert 'role="status"' in tag
            assert 'aria-live="polite"' in tag

    def test_unknown_server_settings_interrupt_a_screen_reader(self, page: str) -> None:
        """A failed features read disables the switches the notice describes."""
        for notice_id in ("roUnknownNotice", "policyUnknownNotice"):
            tag = _tag_at(page, notice_id)
            assert 'role="alert"' in tag
            assert 'aria-live="assertive"' in tag

    def test_the_script_keeps_the_tab_state_and_arrow_keys(
        self, settings_script: str
    ) -> None:
        for name in ("aria-selected", "tabIndex", "ArrowRight", "ArrowLeft"):
            assert name in settings_script
        assert "setStatusAlert" in settings_script


class TestInlinedFiles:
    def test_the_page_runs_the_shipped_script_with_the_tool_lists_filled_in(
        self, settings_script: str
    ) -> None:
        expected = (
            _shipped_script()
            .replace(
                "__HA_MCP_DEFAULT_PINNED__", json.dumps(sorted(DEFAULT_PINNED_TOOLS))
            )
            .replace("__HA_MCP_MANDATORY__", json.dumps(sorted(MANDATORY_TOOLS)))
        )

        assert settings_script == expected

    def test_the_shipped_script_cannot_end_its_script_tag_early(self) -> None:
        assert "</script>" not in _shipped_script()

    def test_the_page_carries_the_shipped_stylesheet_once(self, page: str) -> None:
        assert page.count(f"<style>{_shipped_stylesheet()}</style>") == 1

    def test_the_shipped_stylesheet_cannot_end_its_style_tag_early(self) -> None:
        assert "</style>" not in _shipped_stylesheet()

    def test_every_placeholder_is_filled_on_every_request(self, page: str) -> None:
        template = (_SHIPPED / "settings.html").read_text(encoding="utf-8")

        for token in _PER_REQUEST_TOKENS:
            assert template.count(token) == 1
        assert "__HA_MCP_" not in page


_SIDES = {"left": "right", "right": "left"}
_SIDE_RE = re.compile(r"(?<![a-z])(left|right)(?![a-z])")


def _rule_bodies(page: str) -> list[str]:
    """The declaration blocks of the page's stylesheets and its style attributes."""
    sheets = re.findall(r"<style[^>]*>(.*?)</style>", page, re.S)
    css = re.sub(r"/\*.*?\*/", "", "".join(sheets), flags=re.S)
    attributes = re.findall(
        r"""\sstyle\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", page
    )
    return re.findall(r"\{([^{}]*)\}", css) + ["".join(forms) for forms in attributes]


def test_a_right_to_left_page_mirrors_every_side_the_page_sets(page: str) -> None:
    """A side named left or right stays put in Hebrew, so a knob, an indent or
    an icon lands on the wrong side; start and end follow the text direction.
    ``left: 0; right: 0`` names both sides alike and mirrors itself."""
    physical = []
    for body in _rule_bodies(page):
        declared = {
            prop.strip().lower(): re.sub(
                r"\s*!\s*important$", "", value.strip().lower()
            )
            for prop, _, value in (d.partition(":") for d in body.split(";"))
            if value.strip()
        }
        for prop, value in declared.items():
            if _SIDE_RE.search(prop):
                mirror = _SIDE_RE.sub(lambda m: _SIDES[m[1]], prop)
                if declared.get(mirror) != value:
                    physical.append(f"{prop}: {value}")
            elif prop in ("float", "clear", "text-align") and value in _SIDES:
                physical.append(f"{prop}: {value}")
    assert physical == []


class TestPolicyScopeNotice:
    """#2515: a rule gates one tool, not a capability another tool also reaches."""

    def test_the_notice_sits_in_the_rules_section(self, page: str) -> None:
        rules_section = page.split('<section id="policy-rules">', 1)[1]

        assert 'data-i18n-html="policies.rules.scope_notice"' in rules_section

    def test_the_notice_names_both_tools(self) -> None:
        english = json.loads((_SHIPPED / "locales" / "en.json").read_text("utf-8"))

        notice = english["messages"]["policies.rules.scope_notice"]

        assert "ha_call_event" in notice
        assert "ha_call_service" in notice


class TestNarrowLayout:
    """#3472: the toolbar and tab strip must stay within the viewport."""

    @staticmethod
    def _declarations(css: str, selector: str) -> dict[str, str]:
        """Merge the declarations of every rule that lists ``selector`` exactly."""
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        merged: dict[str, str] = {}
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            if selector not in {part.strip() for part in selectors.split(",")}:
                continue
            for declaration in body.split(";"):
                prop, _, value = declaration.partition(":")
                if value.strip():
                    merged[prop.strip()] = value.strip()
        return merged

    @staticmethod
    def _inline_lengths(declarations: dict[str, str], prop: str) -> tuple[float, float]:
        values = declarations.get(f"{prop}-inline", declarations[prop]).split()
        start = values[1] if len(values) > 1 else values[0]
        end = values[3] if len(values) > 3 else start
        start = declarations.get(f"{prop}-inline-start", start)
        end = declarations.get(f"{prop}-inline-end", end)
        return float(start.removesuffix("px")), float(end.removesuffix("px"))

    def test_header_controls_stay_inside_a_phone_viewport(self, page: str) -> None:
        """The title and selects must not push the page sideways on a phone."""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=["--no-sandbox"])
            try:
                document = browser.new_page(viewport={"width": 320, "height": 800})
                document.set_content(
                    re.sub(r"<script>.*?</script>", "", page, flags=re.S)
                )
                layout = document.evaluate("""() => {
                    const controls = [...document.querySelectorAll('.header select')];
                    return {
                        viewport: document.documentElement.clientWidth,
                        page: document.documentElement.scrollWidth,
                        controls: controls.map((control) => {
                            const rect = control.getBoundingClientRect();
                            return {left: rect.left, right: rect.right};
                        }),
                    };
                }""")
            finally:
                browser.close()

        assert layout["page"] <= layout["viewport"]
        assert layout["controls"]
        assert all(
            0 <= control["left"] <= control["right"] <= layout["viewport"]
            for control in layout["controls"]
        )

    @pytest.mark.parametrize("width", ["desktop", "phone"])
    def test_the_tab_strip_uses_the_page_gutter(self, width: str) -> None:
        css = _shipped_stylesheet()
        if width == "phone":
            css = css.split("@media (max-width: 640px)", 1)[1]
        else:
            css = css[css.index("  main {") :]
            css = css.split("@media (max-width: 640px)", 1)[0]

        main = self._declarations(css, "main")
        tabs = self._declarations(css, ".tabs")

        assert self._inline_lengths(tabs, "margin") == tuple(
            -gutter for gutter in self._inline_lengths(main, "padding")
        )
        assert self._inline_lengths(tabs, "padding") == self._inline_lengths(
            main, "padding"
        )
