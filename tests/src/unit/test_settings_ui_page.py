"""The settings page as it is served: markup, inline script and stylesheet.

The script and stylesheet ship as files beside the page and are injected
inline; these tests compare the served page with the shipped files.
The viewport tests drive real Chromium; without it they skip, in CI they fail.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from typing import TYPE_CHECKING, Any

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
# One setting of each kind that the Server Settings and Backups tabs render, and
# a policy rule. "env" locks a setting and adds the note that says so.
_ADVANCED: list[dict[str, Any]] = [
    {"field": "verify_ssl", "type": "bool", "value": True, "origin": "env"},
    {"field": "enable_websocket", "type": "bool", "value": True},
    {"field": "ha_tool_concurrency", "type": "int", "value": 0},
    {"field": "log_level", "type": "str", "value": "INFO", "choices": ["INFO"]},
    {"field": "ipv6_allowed_networks", "type": "str", "value": ""},
    {"field": "custom_instructions", "type": "str", "value": "", "multiline": True},
]
_BACKUPS: list[dict[str, Any]] = [
    {"field": "enable_auto_backup", "value": True},
    {"field": "enable_snapshot_actions", "value": True, "origin": "env"},
    {"field": "auto_backup_retain_per_entity", "value": 100},
    {"field": "auto_backup_dir", "value": ""},
]


def _settings_reply(fields: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "success": True,
        "fields": [
            {
                "env_var": field["field"].upper(),
                "section": "operations",
                "origin": "default",
                "editable": "origin" not in field,
                **field,
            }
            for field in fields
        ],
    }


_SETTINGS = {
    "advanced": _settings_reply(_ADVANCED),
    "backup-config": _settings_reply(_BACKUPS),
}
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


@contextmanager
def _served_page(
    language: str, width: int, height: int, **context: Any
) -> Iterator[Page]:
    """The served page, script included, in Chromium."""
    page = render_settings_html(
        Request(
            {
                "type": "http",
                "headers": [],
                "query_string": f"ha_lang={language}".encode(),
            }
        )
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
            document = browser.new_page(
                viewport={"width": width, "height": height}, **context
            )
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


class TestNarrowLayout:
    """#3472, #3445, #3522: the page fits a phone and stays usable on it."""

    @pytest.fixture
    def phone(self, request: pytest.FixtureRequest) -> Iterator[Page]:
        """The page on a 320px touch screen.

        In German unless a test names a language: its longer theme option
        widens the page as soon as ``.header-actions`` cannot shrink, which the
        English one does not.
        """
        language = getattr(request, "param", "de")
        with _served_page(language, 320, 800, has_touch=True) as document:
            yield document

    @pytest.fixture
    def desktop(self) -> Iterator[Page]:
        with _served_page("de", 1600, 800) as document:
            yield document

    @pytest.fixture
    def landscape_phone(self) -> Iterator[Page]:
        """A touch screen wider than the narrow layout's breakpoint."""
        with _served_page("de", 844, 390, has_touch=True) as document:
            yield document

    @pytest.fixture
    def zoomed_desktop(self) -> Iterator[Page]:
        """A 1280px window at 200% zoom: a phone's width, but with a mouse."""
        with _served_page("de", 640, 400) as document:
            yield document

    @pytest.fixture
    def large_print_window(self) -> Iterator[Page]:
        """A mouse, a narrow window, 150% text and a title that takes three lines."""
        with _served_page("es", 320, 700) as document:
            document.evaluate("localStorage.setItem('ha-mcp-font-size', '150')")
            yield document

    @staticmethod
    def _overflow(document: Page) -> int:
        """How far the page or its scrolling area reaches past the screen's side.

        On a touch screen ``<body>`` clips what lies outside ``.content``.
        """
        return int(
            document.evaluate(
                "() => Math.max(...[document.documentElement, document.body,"
                " document.querySelector('.content')].map("
                "(area) => area.scrollWidth - area.clientWidth))"
            )
        )

    @staticmethod
    def _page_height_past_the_screen(document: Page) -> int:
        return int(
            document.evaluate(
                "() => Math.max(...[document.documentElement, document.body].map("
                "(area) => area.scrollHeight - area.clientHeight))"
            )
        )

    @staticmethod
    def _drag_up(document: Page, start: tuple[float, float]) -> None:
        """Move a finger 150px up. Unlike a script, it scrolls only what a user can."""
        touch = document.context.new_cdp_session(document)
        x, y = start
        for step in range(11):
            touch.send(
                "Input.dispatchTouchEvent",
                {
                    "type": "touchMove" if step else "touchStart",
                    "touchPoints": [{"x": x, "y": y - 15 * step}],
                },
            )
        touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

    @staticmethod
    def _open_tools(document: Page, *, llm_api: bool = False) -> None:
        """Load the Tools tab with enough disabled tools to scroll, unfolded.

        The page explains the first two: a beta tool and one the operator locked.
        """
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
                            **(
                                {"disabled_by": "enable_made_up"} if number == 0 else {}
                            ),
                        }
                        for number in range(20)
                    ],
                    "env_pinned": {"ha_made_up_1": "disabled"},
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
    def test_no_tab_outgrows_a_phone(self, phone: Page, panel: str) -> None:
        """Long values and select options must not push a tab sideways, and a
        long tab must scroll inside the page instead of lengthening it."""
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
        assert self._page_height_past_the_screen(phone) <= 0

    @pytest.mark.parametrize("panel", ["entity-visibility", "accessibility"])
    def test_a_tab_introduction_is_not_cut_off(self, phone: Page, panel: str) -> None:
        phone.locator(f"#tab-{panel}").click()

        assert phone.locator(f"#panel-{panel} > .tool-desc").evaluate(
            "(intro) => intro.scrollWidth <= intro.clientWidth"
        )

    @pytest.mark.parametrize("llm_api", [False, True])
    @pytest.mark.parametrize("phone", ["de", "ar"], indirect=True)
    def test_a_tool_row_is_a_card_on_a_phone(self, phone: Page, llm_api: bool) -> None:
        """The whole summary and every switch inside the row."""
        self._open_tools(phone, llm_api=llm_api)
        row = phone.locator(".tool").first
        summary = row.locator(".tool-desc")

        assert summary.inner_text() == _SUMMARY
        assert summary.evaluate("(text) => text.scrollWidth <= text.clientWidth")
        card = row.bounding_box()
        assert card is not None
        groups = row.locator(".toggle-group").all()
        assert len(groups) == (4 if llm_api else 3)
        for group in groups:
            box = group.bounding_box()
            assert box is not None
            assert box["x"] >= card["x"]
            assert box["x"] + box["width"] <= card["x"] + card["width"]
        assert self._overflow(phone) <= 0

    @staticmethod
    def _open_settings(document: Page, panel: str) -> None:
        document.route(
            re.compile("/api/settings/(advanced|backup-config)$"),
            lambda route: route.fulfill(
                json=_SETTINGS[route.request.url.rsplit("/", 1)[1]]
            ),
        )
        document.reload()
        document.locator(f"#tab-{panel}").click()

    @pytest.mark.parametrize("phone", ["de", "he"], indirect=True)
    @pytest.mark.parametrize(
        ("panel", "field", "beside"),
        [
            ("server", "adv:verify_ssl", True),
            ("server", "adv:ha_tool_concurrency", True),
            ("server", "adv:log_level", False),
            ("server", "adv:ipv6_allowed_networks", False),
            ("server", "adv:custom_instructions", False),
            ("backups", "backup:enable_auto_backup", True),
            ("backups", "backup:enable_snapshot_actions", True),
            ("backups", "backup:auto_backup_retain_per_entity", True),
            ("backups", "backup:auto_backup_dir", False),
            ("tool-security-policies", "policy-wait-seconds", True),
            ("tool-security-policies", "policy-rule-effect", False),
        ],
    )
    def test_a_setting_reads_name_control_explanation(
        self, phone: Page, panel: str, field: str, beside: bool
    ) -> None:
        """A lone switch or number sits beside its name, a wider field fills the
        line below; a note on why it is locked comes before the explanation."""
        self._open_settings(phone, panel)
        phone.locator(f"[name='{field}'], [id='{field}']").wait_for(state="attached")

        row, name, control, entry, note, explained = phone.evaluate(
            """(field) => {
                const input = document.getElementsByName(field)[0]
                    || document.getElementById(field);
                const row = input.closest('.feature-row, .adv-row, .backup-field');
                return [
                    row,
                    row.querySelector('.feature-name, .adv-name, .backup-field-label'),
                    input.closest(
                        '.feature-control, .adv-control, .backup-field-control'),
                    input,
                    row.querySelector('.adv-locked-note, .backup-field-locked'),
                    row.querySelector('.feature-help, .adv-help, .backup-field-help'),
                ].map((part) => part?.getBoundingClientRect().toJSON());
            }""",
            field,
        )

        if beside:
            assert control["top"] < name["bottom"]
            assert name["top"] < control["bottom"]
            if phone.evaluate("document.dir") == "ltr":
                first, last = name, control
            else:
                first, last = control, name
            assert first["right"] <= last["left"]
        else:
            assert control["top"] >= name["bottom"]
            assert entry["width"] == row["width"]
        above = max(name["bottom"], control["bottom"])
        if note:
            assert note["top"] >= above
            above = note["bottom"]
        assert explained["top"] >= above
        assert explained["width"] == row["width"]
        assert self._overflow(phone) <= 0

    def test_a_large_font_does_not_split_a_word_of_a_setting_name(
        self, phone: Page
    ) -> None:
        """A number box that grew with the text left the name too little room."""
        self._open_settings(phone, "server")
        phone.evaluate("document.documentElement.style.fontSize = '24px'")

        name = phone.locator("#label-adv-ha_tool_concurrency")
        name.evaluate("(name) => { name.textContent = 'Concurrency' }")

        assert (
            name.evaluate("""(name) => {
            const text = document.createRange();
            text.selectNodeContents(name);
            return text.getClientRects().length;
        }""")
            == 1
        )

    def test_the_approval_minutes_sit_beside_their_label(self, phone: Page) -> None:
        phone.route(
            "**/api/policy/config",
            lambda route: route.fulfill(
                json={"version": 1, "rules": [{"tool_name": "ha_made_up_0"}]}
            ),
        )
        phone.reload()
        phone.locator("#tab-tool-security-policies").click()
        minutes = phone.locator(".policy-remember-minutes")
        minutes.wait_for()

        row, label, field, unit = minutes.evaluate("""(input) => [
            input.closest(".policy-rule-lifetime"),
            input.previousElementSibling, input, input.nextElementSibling,
        ].map((part) => part.getBoundingClientRect().toJSON())""")

        assert label["right"] <= field["left"]
        assert field["right"] == row["right"]
        assert field["top"] < label["bottom"]
        assert unit["top"] >= max(label["bottom"], field["bottom"])

    @pytest.mark.parametrize(
        ("panel", "editable", "locked"),
        [
            ("tools", "tool:ha_made_up_2:enabled", "tool:ha_made_up_1:enabled"),
            ("server", "adv:enable_websocket", "adv:verify_ssl"),
            (
                "backups",
                "backup:enable_auto_backup",
                "backup:enable_snapshot_actions",
            ),
        ],
    )
    def test_an_on_off_setting_is_a_switch(
        self, desktop: Page, panel: str, editable: str, locked: str
    ) -> None:
        """The checkbox under it never shows, and the slider moves it unless the
        setting is locked."""
        if panel == "tools":
            self._open_tools(desktop)
        else:
            self._open_settings(desktop, panel)

        for name, moves in ((editable, True), (locked, False)):
            box = desktop.locator(f"[name='{name}']")
            assert box.evaluate("(box) => getComputedStyle(box).opacity") == "0"
            before = box.is_checked()
            box.locator("xpath=following-sibling::*[@class='slider']").click(force=True)
            assert box.is_checked() == (not before if moves else before)

    def test_the_keyboard_moves_down_a_setting_on_a_phone(self, phone: Page) -> None:
        """A link in the explanation came before the switch shown above it."""
        phone.locator("#tab-tool-security-policies").click()

        shown_first, focused_first = phone.evaluate("""() => {
            const box = document.getElementById('policy-event-decisions-toggle');
            const link = box.closest('.feature-row').querySelector('a');
            return [box.closest('.switch').getBoundingClientRect().bottom
                        <= link.getBoundingClientRect().top,
                    Boolean(box.compareDocumentPosition(link)
                        & Node.DOCUMENT_POSITION_FOLLOWING)];
        }""")

        assert shown_first
        assert focused_first

    def test_every_section_explains_its_control_below_it(self, desktop: Page) -> None:
        misplaced = desktop.evaluate("""() => [...document.querySelectorAll(
            '.a11y-section-title + .a11y-section-help, #transferTitle + .feature-help'
        )].map((text) => text.dataset.i18n)""")

        assert misplaced == []

    @pytest.mark.parametrize(
        ("control", "explanation"),
        [
            ("visibility-enforce", "visibility.enforce.help"),
            (
                "visibility-restrict-report-issue",
                "visibility.enforce.report_issue_help",
            ),
        ],
    )
    def test_each_enforce_option_has_its_own_explanation(
        self, desktop: Page, control: str, explanation: str
    ) -> None:
        assert (
            desktop.locator(f"#{control}").evaluate(
                "(box) => box.closest('label').nextElementSibling.dataset.i18n"
            )
            == explanation
        )

    def test_the_import_result_shows_right_below_the_button(
        self, desktop: Page
    ) -> None:
        """Below the long explanation it would be off a small screen."""
        assert (
            desktop.locator("#transferImport").evaluate(
                "(button) => button.parentElement.nextElementSibling.id"
            )
            == "transferStatus"
        )

    def test_a_list_editor_reads_the_same_on_a_desktop(self, desktop: Page) -> None:
        desktop.route(
            "**/api/settings/oauth-callbacks",
            lambda route: route.fulfill(json={"available": True, "applies": False}),
        )
        desktop.reload()
        desktop.locator("#tab-server").click()
        editor = desktop.locator("#oauthCallbacksBody .list-editor")
        editor.wait_for()

        boxes = [
            editor.locator(part).first.bounding_box()
            for part in (
                ".feature-name",
                "textarea",
                ".feature-locked-note",
                ".feature-info > .feature-help",
            )
        ]
        for above, below in itertools.pairwise(boxes):
            assert above is not None
            assert below is not None
            assert below["y"] >= above["y"] + above["height"]

    def test_a_long_summary_does_not_move_the_switches(self, phone: Page) -> None:
        """The switches follow the identifier; what explains them follows them."""
        self._open_tools(phone)

        for number, note in enumerate((".disabled-by-note", ".feature-locked-note")):
            row = phone.locator(".tool").nth(number)
            assert row.locator(note).count() == 1
            boxes = [
                row.locator(part).bounding_box()
                for part in (
                    ".tool-name",
                    ".tool-meta",
                    ".tool-toggles",
                    note,
                    ".tool-desc",
                )
            ]
            for above, below in itertools.pairwise(boxes):
                assert above is not None
                assert below is not None
                assert below["y"] >= above["y"] + above["height"]

    @pytest.mark.parametrize("font_size", ["16px", "24px"])
    @pytest.mark.parametrize("phone", ["en", "he", "ar", "de"], indirect=True)
    def test_the_title_is_not_cut_off_on_a_phone(
        self, phone: Page, font_size: str
    ) -> None:
        """It takes a second line instead of an ellipsis, and HA-MCP stays whole."""
        phone.evaluate(
            "(size) => { document.documentElement.style.fontSize = size }", font_size
        )
        title = phone.locator(".header h1")

        assert title.evaluate("(text) => text.scrollWidth <= text.clientWidth")
        assert (
            title.evaluate("""(text) => {
                const all = document.createTreeWalker(text, NodeFilter.SHOW_TEXT);
                const lines = new Set();
                while (all.nextNode()) {
                    const start = all.currentNode.data.indexOf('HA-MCP');
                    if (start < 0) continue;
                    const name = document.createRange();
                    name.setStart(all.currentNode, start);
                    name.setEnd(all.currentNode, start + 'HA-MCP'.length);
                    for (const line of name.getClientRects()) {
                        lines.add(Math.round(line.bottom));
                    }
                }
                return lines.size;
            }""")
            == 1
        )
        assert self._overflow(phone) <= 0

    def test_a_large_font_does_not_cut_the_title_in_landscape(
        self, landscape_phone: Page
    ) -> None:
        landscape_phone.evaluate("document.documentElement.style.fontSize = '24px'")

        assert landscape_phone.locator(".header h1").evaluate(
            "(text) => text.scrollWidth <= text.clientWidth"
        )
        assert self._overflow(landscape_phone) <= 0

    def test_a_large_font_grows_the_toolbar_around_its_title(self, phone: Page) -> None:
        phone.evaluate("document.documentElement.style.fontSize = '24px'")

        title, toolbar, strip = (
            phone.locator(part).bounding_box() for part in ("h1", ".header", ".tabs")
        )

        assert title is not None
        assert toolbar is not None
        assert strip is not None
        assert title["y"] >= toolbar["y"]
        assert title["y"] + title["height"] <= toolbar["y"] + toolbar["height"]
        assert strip["y"] >= toolbar["y"] + toolbar["height"]

    @pytest.mark.parametrize("screen", ["phone", "landscape_phone"])
    def test_a_drag_on_a_touch_screen_moves_only_the_content(
        self, screen: str, request: pytest.FixtureRequest
    ) -> None:
        """The page itself has nothing to scroll, so no drag can move the tabs."""
        document: Page = request.getfixturevalue(screen)
        self._open_tools(document)
        document.evaluate("document.querySelector('.content').scrollTop = 0")
        strip = document.locator(".tabs")
        before = strip.bounding_box()
        viewport = document.viewport_size
        assert before is not None
        assert viewport is not None

        self._drag_up(document, (viewport["width"] / 2, viewport["height"] - 40))

        document.wait_for_function(
            "document.querySelector('.content').scrollTop > 0", timeout=5000
        )
        assert strip.bounding_box() == before
        assert self._page_height_past_the_screen(document) <= 0

    @pytest.mark.parametrize("screen", ["phone", "landscape_phone"])
    def test_the_version_footer_scrolls_with_the_content(
        self, screen: str, request: pytest.FixtureRequest
    ) -> None:
        """Fixed to the bottom it would take a quarter of a phone in landscape."""
        document: Page = request.getfixturevalue(screen)
        self._open_tools(document)

        below_at_top, below_at_end = document.evaluate("""() => {
            const content = document.querySelector('.content');
            return [0, content.scrollHeight].map((offset) => {
                content.scrollTop = offset;
                return document.querySelector('footer').getBoundingClientRect().bottom
                    - content.getBoundingClientRect().bottom;
            });
        }""")

        assert below_at_top > 0
        assert below_at_end < 1

    def test_a_phone_prints_more_than_the_first_screen(self, phone: Page) -> None:
        """Printing cuts off what only an inner area can scroll to."""
        self._open_tools(phone)

        phone.emulate_media(media="print")

        assert phone.evaluate(
            "document.documentElement.scrollHeight"
            " > document.documentElement.clientHeight"
        )

    def test_the_tab_labels_do_not_scroll_down(self, desktop: Page) -> None:
        """An iPhone lets a finger drag them out of the strip when they can."""
        self._open_tools(desktop)
        strip = desktop.locator(".tabs").bounding_box()
        assert strip is not None

        desktop.mouse.move(strip["x"] + 40, strip["y"] + 20)
        for _ in range(3):
            desktop.mouse.wheel(0, 100)
        desktop.wait_for_function("scrollY > 0")

        assert desktop.locator(".tabs").evaluate("(strip) => strip.scrollTop") == 0

    @pytest.mark.parametrize("screen", ["desktop", "zoomed_desktop"])
    def test_page_down_works_with_a_mouse_before_any_click(
        self, screen: str, request: pytest.FixtureRequest
    ) -> None:
        document: Page = request.getfixturevalue(screen)
        self._open_tools(document)
        document.evaluate("document.activeElement.blur()")

        document.keyboard.press("PageDown")

        document.wait_for_function("scrollY > 0", timeout=5000)

    def test_a_screen_reader_finds_the_tabs_in_the_banner(self, desktop: Page) -> None:
        """They are outside ``<main>``, so a jump between landmarks needs another."""
        assert desktop.get_by_role("banner").get_by_role("tablist").count() == 1

    @pytest.mark.parametrize("screen", ["phone", "desktop"])
    def test_the_skip_link_and_the_next_tab_leave_the_content_uncovered(
        self, screen: str, request: pytest.FixtureRequest
    ) -> None:
        document: Page = request.getfixturevalue(screen)
        self._open_tools(document)
        document.locator(".skip-link").focus()

        for key, focused in (("Enter", "main-content"), ("Tab", "panel-tools")):
            document.keyboard.press(key)
            document.wait_for_function(
                "(id) => document.activeElement.id === id", arg=focused
            )

            content, strip = document.evaluate(
                "() => [document.querySelector('.panel.active')"
                ".getBoundingClientRect().top,"
                " document.querySelector('.tabs').getBoundingClientRect().bottom]"
            )
            assert content >= strip - 1

    def test_a_desktop_page_scrolls_with_its_tabs_in_view(self, desktop: Page) -> None:
        self._open_tools(desktop)

        # A switch is positioned: without a layer of its own the strip would sit
        # below it, and without a background the row would show through.
        assert desktop.evaluate("""() => {
            const control = document.querySelectorAll('.tool .switch')[30];
            scrollBy(0, control.getBoundingClientRect().top - 70);
            const box = control.getBoundingClientRect();
            return document.elementFromPoint(
                box.x + box.width / 2, box.y + box.height / 2
            ).closest('.tabs') !== null;
        }""")
        assert (
            desktop.locator(".tabs").evaluate(
                "(strip) => getComputedStyle(strip).backgroundColor"
            )
            != "rgba(0, 0, 0, 0)"
        )

        scrolled = desktop.evaluate("scrollY")
        desktop.locator("#themeToggle").focus()
        assert desktop.evaluate("scrollY") == scrolled, "focus in the toolbar scrolled"

    @pytest.mark.parametrize("screen", ["phone", "desktop"])
    def test_another_tab_opens_at_its_top(
        self, screen: str, request: pytest.FixtureRequest
    ) -> None:
        document: Page = request.getfixturevalue(screen)
        self._open_tools(document)
        document.locator(".tool").last.scroll_into_view_if_needed()
        offset = "() => scrollY + document.querySelector('.content').scrollTop"
        assert document.evaluate(offset) > 0

        document.locator("#tab-server").click()

        assert document.evaluate(offset) == 0

    @pytest.mark.parametrize("screen", ["phone", "desktop", "large_print_window"])
    def test_a_jump_stops_below_the_tabs(
        self, screen: str, request: pytest.FixtureRequest
    ) -> None:
        document: Page = request.getfixturevalue(screen)
        self._open_tools(document)

        row, strip = document.evaluate("""() => {
            const row = document.querySelectorAll('.tool')[9];
            row.scrollIntoView({block: 'start'});
            return [row.getBoundingClientRect().top,
                document.querySelector('.tabs').getBoundingClientRect().bottom];
        }""")

        assert strip <= row < strip + 20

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

    @pytest.mark.parametrize("screen", ["phone", "desktop"])
    def test_the_tab_strip_lines_up_with_the_content(
        self, screen: str, request: pytest.FixtureRequest
    ) -> None:
        document: Page = request.getfixturevalue(screen)

        strip, content, first_tab, panel = (
            document.locator(part).bounding_box()
            for part in (".tabs", "main", ".tab.active", ".panel.active")
        )

        assert strip is not None
        assert content is not None
        assert first_tab is not None
        assert panel is not None
        assert (strip["x"], strip["width"]) == (content["x"], content["width"])
        assert first_tab["x"] == panel["x"]
