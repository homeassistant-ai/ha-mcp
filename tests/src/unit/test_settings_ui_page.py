"""The settings page as it is served: markup, inline script and stylesheet.

The script and stylesheet ship as files beside the page and are injected
inline; these tests compare the served page with the shipped files.
The viewport tests drive real Chromium; without it they skip, in CI they fail.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from importlib.resources import files
from typing import TYPE_CHECKING

import pytest
from starlette.requests import Request

from ha_mcp.settings_ui import MANDATORY_TOOLS, render_settings_html
from ha_mcp.transforms import DEFAULT_PINNED_TOOLS

from ._js_harness import missing_dep
from ._settings_ui_app import settings_world as settings_world

if TYPE_CHECKING:
    from playwright.sync_api import Page

_SHIPPED = files("ha_mcp.settings_ui")
_PANELS = (
    "tools",
    "server",
    "backups",
    "tool-security-policies",
    "entity-visibility",
    "accessibility",
)
# Several lines long at phone width.
_SUMMARY = "Shows every word of a long tool summary on a phone. " * 4 + "The end."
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

    def test_a_switch_that_cannot_be_trusted_interrupts_a_screen_reader(
        self, page: str
    ) -> None:
        """A failed features read disables the switches the notice describes, and
        with an unreadable settings file the user's settings are not in use."""
        for notice_id in (
            "roUnknownNotice",
            "policyUnknownNotice",
            "settingsFileNotice",
        ):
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
    """#3472, #3445: the page fits a phone and stays usable on it."""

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

    @pytest.fixture
    def phone(self, request: pytest.FixtureRequest) -> Iterator[Page]:
        """The served page, script included, in Chromium at a 320px viewport.

        In German unless a test names a language: its longer theme option
        widens the page as soon as ``.header-actions`` cannot shrink, which the
        English one does not.
        """
        query = f"ha_lang={getattr(request, 'param', 'de')}".encode()
        page = render_settings_html(
            Request({"type": "http", "headers": [], "query_string": query})
        )
        url = "http://settings.test/mcp/settings"
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            missing_dep("playwright not installed — run `uv sync --group dev`")
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(args=["--no-sandbox"])
            except Error as error:
                missing_dep(
                    "Chromium did not start — run `uv run playwright install "
                    f"chromium` to enable the viewport tests\n{error}"
                )
            with browser:
                document = browser.new_page(viewport={"width": 320, "height": 800})
                document.route(
                    "**/*",
                    lambda route: (
                        route.fulfill(body=page, content_type="text/html")
                        if route.request.url == url
                        else route.abort()
                    ),
                )
                document.goto(url)
                yield document

    @staticmethod
    def _overflow(document: Page) -> int:
        return int(
            document.evaluate(
                "() => document.documentElement.scrollWidth"
                " - document.documentElement.clientWidth"
            )
        )

    @staticmethod
    def _open_tools(document: Page, *, llm_api: bool = False) -> None:
        """Load the Tools tab with enough disabled tools to scroll, unfolded."""
        document.route(
            "**/api/settings/tools",
            lambda route: route.fulfill(
                json={
                    "tools": [
                        {
                            "name": f"ha_made_up_{number}",
                            "title": f"Made up {number}",
                            "description": _SUMMARY,
                            "primary_tag": "Search",
                            "category": "read",
                        }
                        for number in range(20)
                    ],
                    "states": {
                        f"ha_made_up_{number}": "disabled" for number in range(20)
                    },
                    "llm_api_available": llm_api,
                }
            ),
        )
        document.reload()
        document.locator(".group-name").click()
        document.locator(".tool").last.wait_for()

    def test_header_controls_stay_inside_a_phone_viewport(self, phone: Page) -> None:
        """The title and selects must not push the page sideways on a phone."""
        # The page's script fills the language select; empty, it is narrow
        # enough to fit whatever the stylesheet says.
        assert phone.locator("#languageToggle option").count() > 1

        assert self._overflow(phone) <= 0
        for control in phone.locator(".header select").all():
            box = control.bounding_box()
            assert box is not None
            assert box["x"] >= 0
            assert box["x"] + box["width"] <= 320

    @pytest.mark.parametrize("phone", ["de", "ar"], indirect=True)
    @pytest.mark.parametrize("panel", _PANELS)
    def test_no_tab_widens_a_phone(self, phone: Page, panel: str) -> None:
        """Long values and select options must not push a tab sideways."""
        unbroken = "a" * 80
        phone.route(
            "**/api/settings/oauth-callbacks",
            lambda route: route.fulfill(
                json={
                    "available": True,
                    "applies": True,
                    "default_allowlist": [f"https://example.com/{unbroken}"],
                }
            ),
        )
        phone.route(
            "**/api/settings/backups?*",
            lambda route: route.fulfill(
                json={"success": True, "backup_dir": f"/config/{unbroken}"}
            ),
        )
        phone.reload()

        phone.locator(f"#tab-{panel}").click()
        shown = {"server": "#oauthCallbacksBody", "backups": "#backupState"}
        if panel in shown:
            phone.locator(shown[panel]).get_by_text(unbroken).wait_for()

        assert phone.locator(f"#panel-{panel}").is_visible()
        assert self._overflow(phone) <= 0

    @pytest.mark.parametrize("panel", ["entity-visibility", "accessibility"])
    def test_a_tab_introduction_is_not_cut_off(self, phone: Page, panel: str) -> None:
        phone.locator(f"#tab-{panel}").click()

        assert phone.locator(f"#panel-{panel} > .tool-desc").evaluate(
            "(intro) => intro.scrollWidth <= intro.clientWidth"
        )

    @pytest.mark.parametrize("llm_api", [False, True])
    @pytest.mark.parametrize("phone", ["de", "ar"], indirect=True)
    def test_a_tool_row_is_a_card_on_a_phone(self, phone: Page, llm_api: bool) -> None:
        """The whole summary, then every switch inside the row below it."""
        self._open_tools(phone, llm_api=llm_api)
        row = phone.locator(".tool").first
        summary = row.locator(".tool-desc")

        assert summary.inner_text() == _SUMMARY
        assert summary.evaluate("(text) => text.scrollWidth <= text.clientWidth")
        card, text = row.bounding_box(), summary.bounding_box()
        assert card is not None
        assert text is not None
        groups = row.locator(".toggle-group").all()
        assert len(groups) == (4 if llm_api else 3)
        for group in groups:
            box = group.bounding_box()
            assert box is not None
            assert box["y"] >= text["y"] + text["height"]
            assert box["x"] >= card["x"]
            assert box["x"] + box["width"] <= card["x"] + card["width"]
        assert self._overflow(phone) <= 0

    def test_a_disabled_switch_hides_its_checkbox(self, phone: Page) -> None:
        self._open_tools(phone)
        checkbox = phone.locator(".tool .switch input:disabled").first

        assert checkbox.evaluate("(box) => getComputedStyle(box).opacity") == "0"

    def test_the_tabs_stay_in_view_and_open_at_the_top(self, phone: Page) -> None:
        """Far down a list the strip sits under the toolbar, above the rows."""
        self._open_tools(phone)
        phone.evaluate("scrollTo(0, 2000)")

        assert phone.evaluate("scrollY") == 2000
        # A switch is positioned: without a layer of its own the strip would sit
        # below it, and without a background the row would show through.
        assert phone.evaluate("""() => {
            const control = document.querySelectorAll('.tool .switch')[30];
            scrollBy(0, control.getBoundingClientRect().top - 70);
            const box = control.getBoundingClientRect();
            return document.elementFromPoint(
                box.x + box.width / 2, box.y + box.height / 2
            ).closest('.tabs') !== null;
        }""")
        assert (
            phone.locator(".tabs").evaluate(
                "(strip) => getComputedStyle(strip).backgroundColor"
            )
            != "rgba(0, 0, 0, 0)"
        )

        scrolled = phone.evaluate("scrollY")
        phone.locator("#themeToggle").focus()
        assert phone.evaluate("scrollY") == scrolled, "focus in the toolbar scrolled"

        phone.locator("#tab-server").click()

        assert phone.evaluate("scrollY") == 0

    def test_a_jump_stops_below_the_tabs(self, phone: Page) -> None:
        self._open_tools(phone)

        row, strip = phone.evaluate("""() => {
            const row = document.querySelectorAll('.tool')[9];
            row.scrollIntoView({block: 'start'});
            return [row.getBoundingClientRect().top,
                document.querySelector('.tabs').getBoundingClientRect().bottom];
        }""")

        assert row >= strip

    def test_a_failed_restart_message_stays_inside_its_button(
        self, phone: Page
    ) -> None:
        """The restart banner fits a phone, and its button grows with its text."""
        text_overflow = phone.evaluate("""() => {
            document.getElementById('restartNotice').classList.add('show');
            const button = document.getElementById('restartBtn');
            button.style.display = '';
            button.textContent = t('errors.server_not_back');
            const text = document.createRange();
            text.selectNodeContents(button);
            return text.getBoundingClientRect().height - button.clientHeight;
        }""")

        assert text_overflow <= 0
        assert self._overflow(phone) <= 0

    def test_the_restart_notice_keeps_its_text_readable_on_a_phone(
        self, phone: Page
    ) -> None:
        """The button moves below the text instead of squeezing it to a sliver."""
        text_width, button_width = phone.evaluate("""() => {
            document.getElementById('restartNotice').classList.add('show');
            const button = document.getElementById('restartBtn');
            button.style.display = '';
            return [document.getElementById('restartNoticeText'), button].map(
                (element) => element.getBoundingClientRect().width);
        }""")

        assert text_width >= button_width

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
