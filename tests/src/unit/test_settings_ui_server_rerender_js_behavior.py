"""What the Server Settings tab shows after toggles and saves (#3387)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from ._js_harness import run_script
from ._settings_ui_dom import DEFAULT_FETCHES, MIN_DOM


def _flag(value: bool | int, kind: str = "bool") -> dict:
    return {"value": value, "origin": "default", "editable": True, "type": kind}


_FLAGS = {
    "enable_tool_search": _flag(False),
    "tool_search_max_results": _flag(5, "int"),
    "enable_beta_features": _flag(True),
    "enable_code_mode": _flag(True),
    "enable_mandatory_bps": _flag(True),
    "enable_strict_mandatory_bps": _flag(False),
    "enable_tool_security_policies": _flag(False),
    "enable_filesystem_tools": _flag(True),
    "enable_yaml_config_editing": _flag(True),
    "enable_yaml_edit_confirm": _flag(True),
    "enable_yaml_packages_script": _flag(True),
    "redact_secrets": _flag(True),
}
_ADVANCED = [
    ("code_mode_max_duration", "beta_codemode"),
    ("code_mode_max_memory", "beta_codemode"),
    ("extra_yaml_write_keys", "beta_yamlkeys"),
    ("redact_app_option_keys", "redact_keys"),
    ("fuzzy_threshold", "search"),
]


def _run(settings_script: str, invoke: str, pinned: str | None = None) -> Any:
    """Run ``invoke``, in which ``reply`` answers every POST, and return ``shown``.

    An environment variable sets the flag ``pinned``.
    """
    flags = {k: {**v, "editable": k != pinned} for k, v in _FLAGS.items()}
    result = run_script(
        settings_script,
        initial_html=MIN_DOM,
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/features": {
                "json": {
                    "flags": flags,
                    "beta_sub_flags": [
                        "enable_code_mode",
                        "enable_filesystem_tools",
                        "enable_yaml_config_editing",
                    ],
                }
            },
            "/api/settings/advanced": {
                "json": {
                    "fields": [
                        {"field": field, "section": section, **_flag(60, "int")}
                        for field, section in _ADVANCED
                    ]
                }
            },
            "/api/settings/fs-custom-paths": {
                "json": {"success": True, "available": True, "paths": ["www"]}
            },
        },
        invoke="""
            const wait = (ms) => new Promise(r => setTimeout(r, ms));
            await wait(300);
            const answer = (status, body) => ({
              ok: status < 400, status, json: async () => body,
            });
            let reply = async () => answer(200, {success: true});
            const load = globalThis.fetch;
            window.fetch = globalThis.fetch = (url, init) => (
              init && init.method === 'POST' ? reply(url) : load(url, init)
            );
            const flag = (name) => document.querySelector(`[name="feature:${name}"]`);
            const duration = () => document.querySelector(
              '[data-adv-field="code_mode_max_duration"]');
            const edit = (el, value, event) => {
              el.value = value;
              el.dispatchEvent(new Event(event, {bubbles: true}));
            };
            const editor = () => document.getElementById('fsCustomPathsInput');
            const status = () => document.getElementById('fsCustomPathsStatus');
            const button = () => document.getElementById('fsCustomPathsSave');
            let shown;
        """
        + invoke
        + "console.log('shown', JSON.stringify(shown));",
    )
    logged = next(e["args"] for e in result.console if e["args"][0] == "shown")
    return json.loads(logged[1])


_REFUSED = "return answer(400, {error: {message: 'no'}});"
_LOST = "throw new Error('offline');"
_SAVED = "return answer(200, {});"


@pytest.mark.parametrize("parent", ["enable_code_mode", "enable_filesystem_tools"])
def test_a_toggle_leaves_other_edits_alone(parent: str, settings_script: str) -> None:
    assert _run(
        settings_script,
        f"""
        const field = duration();
        field.focus();
        field.value = '12';
        flag('enable_tool_search').click();
        flag('{parent}').click();
        flag('{parent}').click();
        await wait(10);
        shown = [flag('enable_tool_search').checked, duration().value,
                 document.activeElement === field];
        """,
    ) == [True, "12", True]


@pytest.mark.parametrize("load", ["loadAdvancedSettings", "loadFsCustomPaths"])
def test_a_load_during_a_save_leaves_the_toggle_alone(
    load: str, settings_script: str
) -> None:
    assert _run(
        settings_script,
        f"""
        reply = async () => {{ await wait(100); {_SAVED} }};
        const look = () => [flag('enable_beta_features').checked,
                            duration().disabled, editor().disabled];
        flag('enable_beta_features').click();
        await {load}();
        shown = [look()];
        await wait(150);
        shown.push(look());
        """,
    ) == [[False, True, True], [False, True, True]]


def test_the_rows_keep_their_order_whichever_load_comes_last(
    settings_script: str,
) -> None:
    rows = _run(
        settings_script,
        """
        const bodies = ['featuresBody', 'betaBody'].map(id => document.getElementById(id));
        const rows = () => bodies.map(body => [...body.querySelectorAll('input, textarea')]
          .map(el => (el.name || el.id) + (el.disabled ? ' locked' : '')));
        shown = [rows()];
        await loadAdvancedSettings();
        await loadFsCustomPaths();
        shown.push(rows());
        bodies.forEach(body => { body.innerHTML = ''; });
        await loadFeatureFlags();
        shown.push(rows());
        """,
    )
    expected = [
        [
            "feature:enable_tool_search",
            "feature:tool_search_max_results",
            "feature:enable_tool_security_policies",
            "feature:redact_secrets",
            "adv:redact_app_option_keys",
            "feature:enable_mandatory_bps",
            "feature:enable_strict_mandatory_bps",
        ],
        [
            "feature:enable_beta_features",
            "feature:enable_yaml_config_editing",
            "feature:enable_yaml_edit_confirm",
            "feature:enable_yaml_packages_script",
            "adv:extra_yaml_write_keys",
            "feature:enable_filesystem_tools",
            "fsCustomPathsInput",
            "feature:enable_code_mode",
            "adv:code_mode_max_duration",
            "adv:code_mode_max_memory",
        ],
    ]
    assert rows == [expected] * 3


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_REFUSED, [True, False, False]),
        # No answer: the server is asked, and it still has the toggle on.
        (_LOST, [True, False, False]),
        (_SAVED, [False, True, True]),
    ],
    ids=["refused", "unanswered", "saved"],
)
@pytest.mark.parametrize(
    ("parent", "nested"),
    [
        ("enable_code_mode", ".codemode-sub"),
        ("enable_filesystem_tools", ".fs-custom-paths-sub"),
    ],
)
def test_nested_rows_follow_the_value_the_server_holds(
    parent: str, nested: str, reply: str, expected: list[bool], settings_script: str
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            reply = async () => {{ {reply} }};
            flag('{parent}').click();
            await wait(20);
            const row = document.querySelector('{nested}');
            shown = [flag('{parent}').checked, row.classList.contains('dimmed'),
                     row.querySelector('input, textarea').disabled];
            """,
        )
        == expected
    )


@pytest.mark.parametrize("parent", ["enable_beta_features", "enable_filesystem_tools"])
def test_a_note_replaces_the_paths_editor_while_it_is_locked(
    parent: str, settings_script: str
) -> None:
    note = "Enable beta features and filesystem tools above to edit."
    assert _run(
        settings_script,
        f"""
        const note = document.getElementById('fsCustomPathsLock');
        const look = () => [!!editor().closest('.hidden'),
                            note.classList.contains('hidden') || note.textContent];
        shown = [look()];
        flag('{parent}').click();
        shown.push(look());
        """,
    ) == [[False, True], [True, note]]


@pytest.mark.parametrize(
    "field",
    [
        "enable_tool_search",
        "tool_search_max_results",
        "enable_code_mode",
        "enable_strict_mandatory_bps",
    ],
)
def test_a_flag_set_by_the_environment_cannot_be_edited(
    field: str, settings_script: str
) -> None:
    look = f"shown = flag('{field}').disabled;"
    assert _run(settings_script, look, pinned=field) is True
    assert _run(settings_script, look) is False


@pytest.mark.parametrize(
    ("field", "values", "replies", "expected"),
    [
        ("enable_strict_mandatory_bps", [True], [_REFUSED], False),
        ("tool_search_max_results", [999], [_REFUSED], 5),
        ("enable_filesystem_tools", [False, True], [_REFUSED, _REFUSED], True),
        ("tool_search_max_results", [999, 7], [_REFUSED, _SAVED], 7),
        ("enable_code_mode", [False, True, False], [_REFUSED, _SAVED, _SAVED], False),
    ],
)
def test_the_control_ends_on_the_value_the_server_holds(
    field: str,
    values: list[bool | int],
    replies: list[str],
    expected: bool | int,
    settings_script: str,
) -> None:
    change = (
        f"flag('{field}').click()"
        if isinstance(expected, bool)
        else f"edit(flag('{field}'), String(value), 'change')"
    )
    answers = ", ".join(f"async () => {{ {reply} }}" for reply in replies)
    assert (
        _run(
            settings_script,
            f"""
            const replies = [{answers}];
            reply = async () => {{
              const next = replies.shift();
              await wait(20);
              return next();
            }};
            for (const value of {json.dumps(values)}) {{ {change}; await wait(5); }}
            await wait(80);
            const el = flag('{field}');
            shown = el.type === 'checkbox' ? el.checked : Number(el.value);
            """,
        )
        == expected
    )


def test_a_save_leaves_a_number_that_is_still_being_typed(
    settings_script: str,
) -> None:
    assert (
        _run(
            settings_script,
            """
            const field = flag('tool_search_max_results');
            reply = async () => { await wait(20); return answer(200, {}); };
            edit(field, '7', 'change');
            field.value = '12';
            await wait(60);
            shown = field.value;
            """,
        )
        == "12"
    )


def test_saves_of_one_setting_run_one_after_another(settings_script: str) -> None:
    """The first save is the slowest, and the refused last one goes back to 9."""
    assert _run(
        settings_script,
        f"""
        const field = flag('tool_search_max_results');
        const replies = [[60, async () => {{ {_SAVED} }}], [5, async () => {{ {_SAVED} }}],
                         [5, async () => {{ {_REFUSED} }}]];
        let open = 0;
        let most = 0;
        reply = async () => {{
          const [delay, next] = replies.shift();
          most = Math.max(most, ++open);
          await wait(delay);
          open -= 1;
          return next();
        }};
        for (const value of ['7', '9', '999']) edit(field, value, 'change');
        await wait(150);
        shown = [most, field.value];
        """,
    ) == [1, "9"]


@pytest.mark.parametrize(
    ("field", "server_holds", "expected"),
    [
        (
            "enable_filesystem_tools",
            None,
            ["unknown", "Could not confirm", "alert", False, 0],
        ),
        # The app could not read its saved options and sends its start values.
        (
            "enable_filesystem_tools",
            "warned",
            ["unknown", "Could not confirm", "alert", False, 0],
        ),
        # A settings file that cannot be read: the server sends defaults.
        (
            "enable_filesystem_tools",
            "unreadable",
            ["unknown", "Could not confirm", "alert", False, 0],
        ),
        ("enable_filesystem_tools", True, [True, "Save failed", "alert", False, 0]),
        (
            "enable_filesystem_tools",
            False,
            [False, "Saved. Restart required.", "status", True, 0],
        ),
        ("enable_tool_security_policies", True, [True, "Saved.", "status", False, 1]),
    ],
    ids=["unknown", "start-values", "defaults", "not-landed", "landed", "landed-live"],
)
def test_a_save_without_an_answer_reports_what_the_server_holds(
    field: str, server_holds: bool | str | None, expected: list, settings_script: str
) -> None:
    state, toast, *rest = _run(
        settings_script,
        f"""
        let policyLoads = 0;
        loadPolicyState = async () => {{ policyLoads += 1; }};
        window.fetch = globalThis.fetch = async (url, init) => {{
          if (init && init.method === 'POST') throw new Error('offline');
          const held = {json.dumps(server_holds)};
          if (held === null) throw new Error('offline');
          return answer(200, {{
            flags: {{'{field}': {{value: held === true}}}},
            settings_file_error: held === 'unreadable' ? 'not JSON' : null,
            ...(held === 'warned' ? {{warnings: ['start values']}} : {{}}),
          }});
        }};
        flag('{field}').click();
        await wait(20);
        const toggle = flag('{field}');
        shown = [toggle.indeterminate ? 'unknown' : toggle.checked,
                 document.querySelector('.ha-toast-msg').textContent,
                 document.querySelector('.ha-toast').getAttribute('role'),
                 document.getElementById('restartNotice').classList.contains('show'),
                 policyLoads];
        """,
    )
    assert [state, *rest] == [expected[0], *expected[2:]]
    assert toast.startswith(expected[1])


def test_a_toggle_stays_unknown_until_the_server_confirms_a_value(
    settings_script: str,
) -> None:
    """An unanswered save, then a refused one, then two confirmed ones.

    Each is looked at while its answer is pending and after it.
    """
    assert _run(
        settings_script,
        f"""
        const toggle = flag('enable_code_mode');
        const online = window.fetch;
        const look = () => [toggle.indeterminate ? 'unknown' : toggle.checked, duration().disabled];
        const click = async () => {{
          toggle.click();
          const pending = look();
          await wait(20);
          shown.push([pending, look()]);
        }};
        shown = [];
        window.fetch = globalThis.fetch = async () => {{ {_LOST} }};
        await click();
        window.fetch = globalThis.fetch = online;
        reply = async () => {{ {_REFUSED} }};
        await click();
        reply = async () => {{ {_SAVED} }};
        await click();
        await click();
        """,
    ) == [
        [[False, True], ["unknown", True]],
        [["unknown", True], ["unknown", True]],
        [["unknown", True], [False, True]],
        [[True, False], [True, False]],
    ]


def test_a_lost_save_shows_as_unknown_while_the_next_one_is_pending(
    settings_script: str,
) -> None:
    """The second click is made before the first save turns out to be lost."""
    assert _run(
        settings_script,
        """
        const toggle = flag('enable_code_mode');
        const look = () => [toggle.indeterminate ? 'unknown' : toggle.checked, duration().disabled];
        const online = window.fetch;
        let lose, save;
        window.fetch = globalThis.fetch = (url, init) => new Promise((_, r) => { lose = r; });
        toggle.click();
        await wait(10);
        toggle.click();
        shown = [look()];
        window.fetch = globalThis.fetch = (url, init) => init?.method === 'POST'
          ? new Promise(r => { save = () => r(answer(200, {})); })
          : Promise.reject(new Error('offline'));
        lose(new Error('offline'));
        await wait(10);
        shown.push(look());
        window.fetch = globalThis.fetch = online;
        save();
        await wait(10);
        shown.push(look());
        """,
    ) == [[True, False], ["unknown", True], [True, False]]


@pytest.mark.parametrize(
    "result",
    [
        "load(url)",
        "answer(500, {})",
        "Promise.reject(new Error('offline'))",
        "{ok: true, json: async () => { throw new Error('not JSON'); }}",
    ],
    ids=["loaded", "refused", "offline", "not-json"],
)
def test_a_load_leaves_an_advanced_field_that_is_being_edited(
    result: str, settings_script: str
) -> None:
    assert _run(
        settings_script,
        f"""
        window.fetch = globalThis.fetch = async (url) => {{
          await wait(20);
          return {result};
        }};
        const field = document.querySelector('[data-adv-field="fuzzy_threshold"]');
        const loading = loadAdvancedSettings();
        field.focus();
        field.value = '12';
        await loading;
        shown = [field.isConnected, document.activeElement === field, field.value];
        """,
    ) == [True, True, "12"]


def test_switching_the_security_policies_updates_the_other_tabs(
    settings_script: str,
) -> None:
    assert (
        _run(
            settings_script,
            """
            shown = 0;
            loadPolicyState = async () => { shown += 1; };
            flag('enable_tool_security_policies').click();
            await wait(10);
            """,
        )
        == 1
    )


_SAVE_PATHS = """
    let release;
    reply = (url) => url.includes('fs-custom-paths')
      ? new Promise(r => { release = (...args) => r(answer(...args)); })
      : Promise.resolve(answer(200, {}));
    button().click();
"""


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            "500, {error: {message: 'component refused'}}",
            ["www", "component refused", "alert"],
        ),
        (
            "200, {success: true, paths: ['share'], rejected: ['/etc']}",
            ["share", "Saved. Rejected (blocked or invalid): /etc", "status"],
        ),
        ("200, {success: true, paths: ['share']}", ["share", "Saved.", "status"]),
    ],
    ids=["failed", "rejected", "saved"],
)
def test_a_paths_save_reports_after_its_toggle_was_flipped(
    reply: str, expected: list[str], settings_script: str
) -> None:
    assert _run(
        settings_script,
        f"""
        {_SAVE_PATHS}
        flag('enable_filesystem_tools').click();
        flag('enable_filesystem_tools').click();
        await loadAdvancedSettings();
        shown = [button().disabled, status().textContent];
        release({reply});
        await wait(10);
        shown.push(button().disabled, editor().value, status().textContent,
                   status().getAttribute('role'));
        """,
    ) == [True, "Saving…", False, *expected]


@pytest.mark.parametrize(
    ("rejected", "message"),
    [("[]", ""), ("['/etc']", "Saved. Rejected (blocked or invalid): /etc")],
    ids=["saved", "rejected"],
)
def test_paths_typed_during_a_save_stay(
    rejected: str, message: str, settings_script: str
) -> None:
    assert _run(
        settings_script,
        f"""
        {_SAVE_PATHS}
        await loadAdvancedSettings();
        editor().value = 'www\\ntyped';
        release(200, {{success: true, paths: ['www'], rejected: {rejected}}});
        await wait(10);
        shown = [editor().value, status().textContent, button().disabled];
        """,
    ) == ["www\ntyped", message, False]
