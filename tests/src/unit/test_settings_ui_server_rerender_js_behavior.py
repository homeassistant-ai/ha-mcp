"""What the Server Settings tab shows after toggles and saves (#3387)."""

from __future__ import annotations

import json

import pytest

from ._settings_ui_server_rows import LOST, SERVER, _run

_REFUSED = "return answer(400, {error: {message: 'no'}});"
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
            "feature:read_only_mode",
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
        (LOST, [True, False, False]),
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
        ("tool_search_max_results", [99.5], [_REFUSED], 5),
        ("tool_search_max_results", [7.5], [_SAVED], 7),
        ("tool_search_max_results", [""], [], 5),
        ("tool_search_max_results", [7, ""], [_SAVED], 7),
        ("enable_code_mode", [False, True, False], [_REFUSED, _SAVED, _SAVED], False),
    ],
)
def test_the_control_ends_on_the_value_the_server_holds(
    field: str,
    values: list[bool | float | str],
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
        window.fetch = globalThis.fetch = async () => {{ {LOST} }};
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
    [("[]", "Saved."), ("['/etc']", "Saved. Rejected (blocked or invalid): /etc")],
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
    ) == [
        "www\ntyped",
        f"{message} Your changes since then are not saved yet.",
        False,
    ]


@pytest.mark.parametrize("parent", ["enable_beta_features", "enable_filesystem_tools"])
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("{available: true, paths: ['share']}", "share"),
        ("{available: false, reason: 'need a restart'}", "need a restart"),
    ],
    ids=["applied", "needs-restart"],
)
def test_switching_the_file_tools_on_asks_for_the_paths_again(
    parent: str, answer: str, expected: str, settings_script: str
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            {SERVER}
            flag('{parent}').click();
            await loadFsCustomPaths();
            paths = {answer};
            flag('{parent}').click();
            await wait(20);
            shown = editor()?.value
              ?? document.querySelector('.fs-custom-paths-sub .feature-locked-note').textContent;
            """,
        )
        == expected
    )


@pytest.mark.parametrize("parent", ["enable_beta_features", "enable_filesystem_tools"])
def test_switching_the_file_tools_off_and_on_keeps_the_typed_paths(
    parent: str, settings_script: str
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            editor().value = 'typed';
            flag('{parent}').click();
            await wait(10);
            flag('{parent}').click();
            await wait(20);
            shown = editor().value;
            """,
        )
        == "typed"
    )


@pytest.mark.parametrize(("typed", "expected"), [("", "60"), ("7.5", "7")])
@pytest.mark.parametrize("field", ["fuzzy_threshold", "code_mode_max_duration"])
def test_an_advanced_number_shows_what_is_saved(
    field: str, typed: str, expected: str, settings_script: str
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            const field = document.querySelector('[data-adv-field="{field}"]');
            edit(field, '{typed}', 'change');
            shown = field.value;
            """,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("typed_during", "typed_after", "expected"),
    [
        (None, "", ("70", [70])),
        ("", None, ("70", [70])),
        ("80", None, ("80", [70, 80])),
    ],
    ids=["emptied-after", "emptied-during", "changed-during"],
)
def test_an_advanced_number_follows_a_save(
    typed_during: str | None,
    typed_after: str | None,
    expected: tuple[str, list[int]],
    settings_script: str,
) -> None:
    """The focus in another advanced field holds back the reload after the save."""
    shown = _run(
        settings_script,
        f"""
        const field = document.querySelector('[data-adv-field="fuzzy_threshold"]');
        const sent = [];
        reply = async (url, init) => {{
          sent.push(JSON.parse(init.body).fuzzy_threshold);
          await wait(20);
          return answer(200, {{}});
        }};
        const type = text => {{ if (text !== null) edit(field, text, 'change'); }};
        edit(field, '70', 'change');
        duration().focus();
        const save = saveAdvancedSettings();
        await wait(5);
        type({json.dumps(typed_during)});
        await save;
        type({json.dumps(typed_after)});
        await saveAdvancedSettings();
        shown = [field.value, sent];
        """,
    )
    assert tuple(shown) == expected


# Refuses 999 like the server does, and keeps the bodies that were sent.
_REFUSE_999 = """
    const field = document.querySelector('[data-adv-field="fuzzy_threshold"]');
    const toast = () => document.querySelector('.ha-toast');
    const sent = [];
    reply = async (url, init) => {
      const body = JSON.parse(init.body);
      sent.push(body);
      await wait(20);
      return Object.values(body).some(value => value === 999 || value === '999')
        ? answer(400, {error: {message: "'fuzzy_threshold' must be between 0 and 100"}})
        : answer(200, {});
    };
"""


def test_a_refused_advanced_number_goes_back_and_lets_the_next_one_save(
    settings_script: str,
) -> None:
    """The refused value was sent again with every later edit, so nothing saved."""
    assert _run(
        settings_script,
        f"""
        {_REFUSE_999}
        edit(field, '999', 'change');
        duration().focus();
        await saveAdvancedSettings();
        shown = [field.value, toast().textContent.includes('must be between')];
        edit(duration(), '21', 'change');
        await saveAdvancedSettings();
        shown.push(field.value, duration().value, toast().textContent, sent);
        """,
    ) == [
        "60",
        True,
        "60",
        "21",
        "Saved.",
        [{"fuzzy_threshold": 999}, {"code_mode_max_duration": 21}],
    ]


def test_a_refused_advanced_number_does_not_undo_an_edit_saved_with_it(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        f"""
        {_REFUSE_999}
        _advancedFields.find(f => f.field === 'code_mode_max_duration').restart_required = true;
        edit(field, '999', 'change');
        edit(duration(), '21', 'change');
        duration().focus();
        await saveAdvancedSettings();
        shown = [field.value, duration().value, toast().textContent.includes('must be between'),
                 document.getElementById('restartNotice').classList.contains('show'),
                 Object.keys(_advancedDirty)];
        """,
    ) == ["60", "21", True, True, []]


@pytest.mark.parametrize(
    ("event", "expected"),
    [("input", ["70", []]), ("change", ["70", ["fuzzy_threshold"]])],
    ids=["still-typing", "changed-again"],
)
def test_a_refusal_keeps_what_was_typed_since(
    event: str, expected: list, settings_script: str
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            {_REFUSE_999}
            edit(field, '999', 'change');
            field.focus();
            const save = saveAdvancedSettings();
            await wait(5);
            edit(field, '70', '{event}');
            await save;
            shown = [field.value, Object.keys(_advancedDirty)];
            """,
        )
        == expected
    )


def test_a_number_emptied_while_another_one_saves_is_not_sent(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        f"""
        {_REFUSE_999}
        edit(field, '70', 'change');
        edit(duration(), '21', 'change');
        const save = saveAdvancedSettings();
        await wait(5);
        edit(duration(), '', 'change');
        duration().focus();
        await save;
        shown = [duration().value, sent];
        """,
    ) == ["60", [{"fuzzy_threshold": 70}]]


@pytest.mark.parametrize(
    ("result", "tries"),
    [
        ("answer(502, {error: {code: 'CONNECTION_FAILED', message: 'no answer'}})", 2),
        ("{ok: false, status: 504, json: async () => { throw new Error('HTML'); }}", 2),
        ("Promise.reject(new Error('offline'))", 1),
    ],
    ids=["supervisor", "proxy", "offline"],
)
def test_an_advanced_save_that_may_have_landed_is_sent_again(
    result: str, tries: int, settings_script: str
) -> None:
    assert _run(
        settings_script,
        f"""
        {_REFUSE_999}
        const works = reply;
        let tries = 0;
        reply = async () => {{ tries += 1; return {result}; }};
        edit(field, '70', 'change');
        edit(duration(), '21', 'change');
        duration().focus();
        await saveAdvancedSettings();
        shown = [tries, field.value, duration().value,
                 toast().classList.contains('ha-toast-error')];
        reply = works;
        await saveAdvancedSettings();
        shown.push(sent, Object.keys(_advancedDirty));
        """,
    ) == [
        tries,
        "70",
        "21",
        True,
        [{"fuzzy_threshold": 70}, {"code_mode_max_duration": 21}],
        [],
    ]


@pytest.mark.parametrize("typed", ["x\ny", "x, y"])
def test_a_refused_key_list_goes_back_while_it_has_the_focus(
    typed: str, settings_script: str
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            _advancedFields.forEach(f => {{ if (f.section === 'beta_yamlkeys') {{
              f.type = 'str'; f.value = 'a,b'; }} }});
            renderAdvancedSubRows();
            window.fetch = globalThis.fetch = async (url, init) => init
              ? answer(400, {{error: {{message: 'refused'}}}})
              : answer(200, {{fields: _advancedFields}});
            const keys = document.querySelector('[data-adv-field="extra_yaml_write_keys"]');
            edit(keys, {json.dumps(typed)}, 'change');
            keys.focus();
            await saveAdvancedSettings();
            shown = keys.value;
            """,
        )
        == "a\nb"
    )


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        ("answer(200, {fields: [{field: 'fuzzy_threshold', value: 70}]})", "70"),
        (
            """answer(200, {fields: [{field: 'fuzzy_threshold', value: 50}],
                           warnings: ['start values']})""",
            "60",
        ),
        ("answer(500, {})", "60"),
    ],
    ids=["read", "last-start", "not-read"],
)
def test_a_refusal_shows_what_an_unanswered_save_left_on_the_server(
    read: str, expected: str, settings_script: str
) -> None:
    """Without a usable read, the last value the page knows stands in."""
    assert (
        _run(
            settings_script,
            f"""
            {_REFUSE_999}
            const works = reply;
            reply = async () => {{ throw new Error('offline'); }};
            duration().focus();
            edit(field, '70', 'change');
            await saveAdvancedSettings();
            reply = works;
            const post = globalThis.fetch;
            window.fetch = globalThis.fetch = async (url, init) =>
              init ? post(url, init) : {read};
            edit(field, '999', 'change');
            await saveAdvancedSettings();
            shown = field.value;
            """,
        )
        == expected
    )


def test_options_from_the_last_start_are_shown_as_not_known(
    settings_script: str,
) -> None:
    """The environment sets one flag; its value is known without the app's options."""
    assert _run(
        settings_script,
        f"""
        {SERVER}
        Object.values(held).forEach(f => {{ f.origin = 'addon'; }});
        held.redact_secrets.origin = 'env';
        extra = {{warnings: ['start values']}};
        const notice = document.getElementById('settingsFileNotice');
        const look = () => [
          ...['read_only_mode', 'enable_beta_features', 'enable_strict_mandatory_bps',
              'redact_secrets'].map(name => flag(name).indeterminate),
          document.getElementById('read-only-mode-toggle').indeterminate,
          duration().disabled, notice.classList.contains('show'),
          notice.textContent.startsWith('The saved app (add-on) options')];
        const refresh = async () => {{ await loadPolicyState(); syncReadOnlyToggle(); }};
        await redraw();
        shown = [flag('enable_beta_features').indeterminate];
        await refresh();
        shown.push(look());
        extra = {{}};
        await refresh();
        shown.push(look());
        """,
    ) == [True, [True, True, True, False, True, True, True, True], [False] * 8]


def test_a_refused_read_after_a_lost_save_is_logged_as_such(
    settings_script: str,
) -> None:
    logged = _run(
        settings_script,
        """
        shown = [];
        const log = console.error;
        console.error = (...args) => { shown.push(args.map(String).join(' ')); };
        window.fetch = globalThis.fetch = async (url, init) => {
          if (init?.method === 'POST') throw new Error('offline');
          return answer(500, {});
        };
        flag('enable_code_mode').click();
        await wait(20);
        console.error = log;
        """,
    )
    assert logged == ["confirmFeatureFlag failed: Error: HTTP 500"]


def test_switching_the_beta_master_on_shows_the_saved_nested_toggles(
    settings_script: str,
) -> None:
    """Outside the app, a master that is off makes the server report them as off."""
    assert _run(
        settings_script,
        f"""
        {SERVER}
        held.enable_beta_features.value = false;
        held.enable_code_mode.value = false;
        await redraw();
        const look = () => [flag('enable_code_mode').checked, duration().disabled];
        shown = [look()];
        held.enable_code_mode.value = true;
        flag('enable_beta_features').click();
        await wait(20);
        shown.push(look());
        """,
    ) == [[False, True], [True, False]]


@pytest.mark.parametrize("rereads", ["true", "false"])
@pytest.mark.parametrize(
    ("switch", "field"),
    [
        ("read-only-mode-toggle", "read_only_mode"),
        ("policy-master-toggle", "enable_tool_security_policies"),
    ],
)
def test_a_save_on_another_tab_updates_the_toggle(
    switch: str, field: str, rereads: str, settings_script: str
) -> None:
    """First a lost save here leaves a dash, then the other tab saves."""
    assert _run(
        settings_script,
        f"""
        const toggle = flag('{field}');
        const look = () => toggle.indeterminate ? 'unknown' : toggle.checked;
        window.fetch = globalThis.fetch = async () => {{ {LOST} }};
        toggle.click();
        await wait(20);
        shown = [look()];
        {SERVER}
        rereads = {rereads};
        document.getElementById('{switch}').click();
        await wait(20);
        shown.push(look());
        """,
    ) == ["unknown", True]


@pytest.mark.parametrize(
    "reply",
    [LOST, "return answer(502, {error: {code: 'CONNECTION_FAILED', message: 'x'}});"],
    ids=["no-answer", "502"],
)
def test_a_lost_save_on_another_tab_leaves_a_dash(
    reply: str, settings_script: str
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            window.fetch = globalThis.fetch = async () => {{ {reply} }};
            document.getElementById('read-only-mode-toggle').click();
            await wait(20);
            shown = flag('read_only_mode').indeterminate;
            """,
        )
        is True
    )


def test_a_read_of_the_last_start_keeps_a_number_that_was_saved(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        f"""
        {SERVER}
        const field = flag('tool_search_max_results');
        edit(field, '7', 'change');
        await wait(20);
        held.tool_search_max_results = {{
          ...held.tool_search_max_results, origin: 'addon', value: 5}};
        extra = {{warnings: ['start values']}};
        await loadPolicyState();
        shown = [field.value];
        edit(field, '', 'change');
        await wait(5);
        shown.push(field.value);
        """,
    ) == ["7", "7"]


def test_an_older_load_of_the_paths_keeps_the_typed_text(settings_script: str) -> None:
    assert (
        _run(
            settings_script,
            """
            const delays = [40, 5];
            window.fetch = globalThis.fetch = async () => {
              await wait(delays.shift());
              return answer(200, {available: true, paths: ['www']});
            };
            const older = loadFsCustomPaths();
            await loadFsCustomPaths();
            editor().value = 'typed';
            await older;
            shown = editor().value;
            """,
        )
        == "typed"
    )
