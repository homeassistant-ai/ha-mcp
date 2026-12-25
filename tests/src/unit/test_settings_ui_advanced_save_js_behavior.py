"""Saving the advanced settings of the Server Settings tab (#3387)."""

from __future__ import annotations

import json

import pytest

from ._settings_ui_server_rows import _run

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


def test_an_edit_made_while_the_held_value_is_read_stays(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        f"""
        {_REFUSE_999}
        const post = globalThis.fetch;
        window.fetch = globalThis.fetch = async (url, init) => {{
          if (init) return post(url, init);
          edit(field, '70', 'change');
          duration().focus();
          return answer(200, {{fields: [{{field: 'fuzzy_threshold', value: 65}}]}});
        }};
        edit(field, '999', 'change');
        await saveAdvancedSettings();
        shown = [field.value, _advancedDirty];
        """,
    ) == ["70", {"fuzzy_threshold": 70}]


def test_a_refused_switch_goes_back_while_it_has_the_focus(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        """
            Object.assign(_advancedFields.find(f => f.field === 'fuzzy_threshold'),
                          {type: 'bool', value: false});
            renderAdvancedSection('advSearch', [_advancedFields.find(
              f => f.field === 'fuzzy_threshold')]);
            window.fetch = globalThis.fetch = async (url, init) => init
              ? answer(400, {error: {message: 'refused'}})
              : answer(200, {fields: _advancedFields});
            const box = document.querySelector('[data-adv-field="fuzzy_threshold"]');
            box.focus();
            box.click();
            const clicked = box.checked;
            await saveAdvancedSettings();
            shown = [clicked, box.checked];
            """,
    ) == [True, False]


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (
            "answer(400, {error: {message: `${name} refused.`}})",
            "fuzzy_threshold refused. code_mode_max_duration refused.",
        ),
        (
            "answer(403, {error: `${name} is locked.`})",
            "fuzzy_threshold is locked. code_mode_max_duration is locked.",
        ),
        ("answer(400, {})", "Save failed Save failed"),
        ("Promise.reject(new Error('offline'))", "Network error: Error: offline"),
    ],
    ids=["refused", "text-only", "no-message", "offline"],
)
def test_the_error_names_every_setting_that_did_not_save(
    result: str, message: str, settings_script: str
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            {_REFUSE_999}
            reply = async (url, init) => {{
              const [name] = Object.keys(JSON.parse(init.body));
              return {result};
            }};
            edit(field, '70', 'change');
            edit(duration(), '21', 'change');
            await saveAdvancedSettings();
            shown = toast().querySelector('.ha-toast-msg').textContent;
            """,
        )
        == message
    )


def test_a_restart_one_setting_needs_is_asked_for_after_saving_two(
    settings_script: str,
) -> None:
    assert (
        _run(
            settings_script,
            f"""
            {_REFUSE_999}
            _advancedFields.find(f => f.field === 'fuzzy_threshold').restart_required = true;
            edit(field, '70', 'change');
            edit(duration(), '21', 'change');
            await saveAdvancedSettings();
            shown = document.getElementById('restartNotice').classList.contains('show');
            """,
        )
        is True
    )
