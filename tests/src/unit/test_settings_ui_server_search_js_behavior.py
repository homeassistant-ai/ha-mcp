"""The search field on the settings page's Server Settings tab (#3387)."""

from __future__ import annotations

import json

import pytest

from ha_mcp.settings_ui import render_settings_html

from ._js_harness import _assert_clean_init, extract_script_body, run_script
from ._settings_ui_dom import DEFAULT_FETCHES


def _flag(value: bool) -> dict:
    return {"value": value, "origin": "default", "editable": True, "type": "bool"}


def _field(name: str, section: str) -> dict:
    return {
        "field": name,
        "section": section,
        "value": 60,
        "type": "int",
        "origin": "default",
        "editable": True,
    }


def _visible(
    invoke: str, *, beta_on: bool = True, fetches: dict | None = None
) -> list[str]:
    """Headings, settings, load errors and empty cards the tab shows after ``invoke``."""
    page = render_settings_html()
    result = run_script(
        extract_script_body(page),
        initial_html=page,
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/features": {
                "json": {
                    "flags": {
                        "enable_tool_search": _flag(False),
                        "enable_beta_features": _flag(beta_on),
                        "enable_code_mode": _flag(True),
                        "enable_filesystem_tools": _flag(True),
                        "enable_mandatory_bps": _flag(False),
                        "enable_strict_mandatory_bps": _flag(False),
                    },
                    "beta_sub_flags": ["enable_code_mode", "enable_filesystem_tools"],
                }
            },
            "/api/settings/advanced": {
                "json": {
                    "fields": [
                        _field("fuzzy_threshold", "search"),
                        _field("script_config_time_budget", "search"),
                        _field("code_mode_max_duration", "beta_codemode"),
                        {
                            **_field("strict_bps_ungated_tools", "strict_bps"),
                            "type": "str",
                            "value": "",
                            "options": ["ha_call_service"],
                        },
                    ],
                    # Puts a note between the sidecar heading and its section.
                    "is_stdio": False,
                }
            },
            "/api/settings/oauth-callbacks": {
                "json": {"available": True, "applies": True, "allowlist": []}
            },
            "/api/settings/fs-custom-paths": {"json": {"available": True, "paths": []}},
            **(fetches or {}),
        },
        invoke="""
            const search = (query) => {
              const box = document.getElementById('serverSearch');
              box.value = query;
              box.dispatchEvent(new Event('input'));
            };
            await new Promise(r => setTimeout(r, 300));
        """
        + invoke
        + """
            await new Promise(r => setTimeout(r, 0));
            const panel = document.getElementById('panel-server');
            const shown = (el) => el === panel
              || (getComputedStyle(el).display !== 'none' && shown(el.parentElement));
            const names = [...panel.querySelectorAll(
              'h2, .feature-name, .adv-name, .feature-help:only-child, .adv-help:only-child,'
              + '.adv-section-note, .danger-btn')]
              .filter(shown).map(el => el.textContent);
            panel.querySelectorAll('#featuresBody, .adv-section').forEach(card => {
              if (shown(card) && ![...card.children].some(shown)) names.push('empty card');
            });
            console.log('visible', JSON.stringify(names));
        """,
    )
    _assert_clean_init(result)
    logged = next(e["args"] for e in result.console if e["args"][0] == "visible")
    return json.loads(logged[1])


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # Only the help texts of these two settings contain the word.
        (
            "  PYTHON  ",
            [
                "Beta features (dangerous)",
                "Enable beta features (master)",
                "Enable custom tool sandbox (beta)",
            ],
        ),
        ("fuzzy", ["Search & matching", "Fuzzy-search threshold"]),
        ("webhook id", ["Export and import HA-MCP settings"]),
        ("no such setting", []),
    ],
    ids=["help-text", "name", "transfer-section", "no-match"],
)
def test_search_keeps_settings_whose_name_or_help_matches(
    query: str, expected: list[str]
) -> None:
    assert _visible(f"search({json.dumps(query)});") == expected


def test_clearing_the_search_brings_every_setting_back() -> None:
    unfiltered = _visible("")
    assert "Fuzzy-search threshold" in unfiltered
    assert "Enable tool search" in unfiltered
    assert "Operations" in unfiltered  # a section without rows keeps its heading
    assert _visible("search('fuzzy'); search('');") == unfiltered


_NESTED = [
    "Beta features (dangerous)",
    "Enable beta features (master)",
    "Enable custom tool sandbox (beta)",
    "Code-mode max duration (s)",
]


@pytest.mark.parametrize("beta_on", [True, False])
def test_a_nested_match_keeps_the_toggles_above_it(beta_on: bool) -> None:
    assert _visible("search('max duration');", beta_on=beta_on) == _NESTED


def test_a_tool_of_strict_mode_is_found_below_both_its_toggles() -> None:
    assert _visible("search('ha_call_service');") == [
        "Attach best-practice skills on writes",
        "Strict best-practices mode",
        "Best-practices key per tool",
    ]


def test_switching_a_parent_on_keeps_it_in_view() -> None:
    toggle = (
        "document.querySelector('[name=\"feature:enable_mandatory_bps\"]').click();"
    )
    query = "search('strict');"
    filtered = _visible(query)
    assert len(filtered) == 3
    assert _visible(query + toggle) == filtered


def test_a_failed_load_stays_visible_under_a_search() -> None:
    failed = {"status": 500, "json": {}}
    fetches = {
        "/api/settings/features": failed,
        "/api/settings/advanced": failed,
    }
    errors = [
        "Feature flags unavailable (HTTP 500).",
        "Search & matching",
        "Advanced settings unavailable (HTTP 500).",
    ]
    assert _visible("search('fuzzy');", fetches=fetches) == errors


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        (
            "oauth-callbacks",
            [
                "Remote access",
                "Allowed OAuth callback URLs",
                "Search & matching",
                "Fuzzy-search threshold",
            ],
        ),
        (
            "fs-custom-paths",
            [
                "Search & matching",
                "Fuzzy-search threshold",
                "Beta features (dangerous)",
                "Enable beta features (master)",
                "Enable filesystem tools (beta)",
                "Custom filesystem paths (advanced)",
            ],
        ),
    ],
)
@pytest.mark.parametrize("failure", [{"status": 500, "json": {}}, {"throw": "offline"}])
def test_a_list_that_failed_to_load_stays_visible_under_a_search(
    route: str, expected: list[str], failure: dict
) -> None:
    shown = _visible("search('fuzzy');", fetches={f"/api/settings/{route}": failure})
    assert shown == expected


def test_paths_that_failed_to_load_are_filtered_while_locked() -> None:
    fetches = {"/api/settings/fs-custom-paths": {"status": 500, "json": {}}}
    assert _visible("search('fuzzy');", beta_on=False, fetches=fetches) == [
        "Search & matching",
        "Fuzzy-search threshold",
    ]


@pytest.mark.parametrize(
    ("query", "beta_on"),
    [("fuzzy", False), ("save paths", True), ("above to edit", False)],
    ids=["load-error", "editor", "lock-note"],
)
def test_the_search_follows_a_toggle_that_locks_rows(query: str, beta_on: bool) -> None:
    toggle = f"""
        const load = window.fetch;
        window.fetch = globalThis.fetch = async (url, init) => {{
          const resp = await load(url, init);
          if (init || !url.includes('/features')) return resp;
          const body = await resp.json();
          body.flags.enable_beta_features.value = {json.dumps(not beta_on)};
          return {{ok: true, status: 200, json: async () => body}};
        }};
        document.querySelector('[name="feature:enable_beta_features"]').click();
        await new Promise(r => setTimeout(r, 20));
    """
    search = f"search('{query}');"
    failed = {"/api/settings/fs-custom-paths": {"status": 500, "json": {}}}
    fetches = failed if query == "fuzzy" else {}
    toggled = _visible(search + toggle, beta_on=beta_on, fetches=fetches)
    assert toggled == _visible(search, beta_on=not beta_on, fetches=fetches)
    assert toggled != _visible(search, beta_on=beta_on, fetches=fetches)


@pytest.mark.parametrize(("beta_on", "found"), [(True, True), (False, False)])
def test_the_hidden_paths_editor_is_not_searched(beta_on: bool, found: bool) -> None:
    shown = _visible("search('save paths');", beta_on=beta_on)
    assert ("Custom filesystem paths (advanced)" in shown) is found


@pytest.mark.parametrize(("beta_on", "found"), [(True, False), (False, True)])
def test_the_lock_note_is_searched_only_while_it_shows(
    beta_on: bool, found: bool
) -> None:
    shown = _visible("search('filesystem tools above to edit');", beta_on=beta_on)
    assert ("Custom filesystem paths (advanced)" in shown) is found


def test_the_options_of_a_dropdown_are_not_searched() -> None:
    choice = {**_field("fuzzy_threshold", "search"), "choices": ["zebra", "lion"]}
    fetches = {"/api/settings/advanced": {"json": {"fields": [choice]}}}
    assert "Fuzzy-search threshold" in _visible("", fetches=fetches)
    assert _visible("search('zebra');", fetches=fetches) == []


def test_the_text_in_an_editor_is_not_searched() -> None:
    """A textarea's markup holds the text it was drawn with, not the current one."""
    editor = {**_field("custom_instructions", "tools_surface"), "type": "str"}
    editor |= {"multiline": True, "value": "zebra"}
    fetches = {"/api/settings/advanced": {"json": {"fields": [editor]}}}
    assert "Custom server instructions" in _visible("", fetches=fetches)
    assert _visible("search('zebra');", fetches=fetches) == []


def test_paths_the_server_could_not_load_stay_visible_under_a_search() -> None:
    failed = {"available": False, "load_failed": True, "reason": "Could not reach"}
    fetches = {"/api/settings/fs-custom-paths": {"json": failed}}
    assert "Custom filesystem paths (advanced)" in _visible(
        "search('fuzzy');", fetches=fetches
    )


def test_paths_that_are_unavailable_by_design_are_filtered() -> None:
    disabled = {"available": False, "load_failed": False, "reason": "disabled"}
    fetches = {"/api/settings/fs-custom-paths": {"json": disabled}}
    assert "Custom filesystem paths (advanced)" in _visible("", fetches=fetches)
    assert _visible("search('fuzzy');", fetches=fetches) == [
        "Search & matching",
        "Fuzzy-search threshold",
    ]


def test_a_load_that_fails_after_typing_shows_its_error() -> None:
    assert _visible(
        """
        search('max duration');
        window.fetch = globalThis.fetch = async () => ({ok: false, status: 500});
        await loadAdvancedSettings();
        """
    ) == ["Search & matching", "Advanced settings unavailable (HTTP 500).", *_NESTED]


def test_a_section_that_loads_after_typing_shows_its_match() -> None:
    assert _visible(
        """
        document.getElementById('oauthCallbacksBody').innerHTML = '';
        search('OAuth callback');
        await loadOAuthCallbacks();
        """
    ) == ["Remote access", "Allowed OAuth callback URLs"]


def test_the_sidecar_stop_button_is_filtered_like_a_setting() -> None:
    show = "document.getElementById('sidecarStopRow').style.display = '';"
    button = "Permanently disable settings server"
    assert button in _visible(show)
    assert _visible(show + "search('permanently disable');") == [button]
    assert _visible(show + "search('no such setting');") == []
