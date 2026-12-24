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
}


def _run(settings_script: str, invoke: str) -> Any:
    """Run ``invoke``, in which ``reply`` answers every POST, and return ``shown``."""
    result = run_script(
        settings_script,
        initial_html=MIN_DOM + '<input id="other" data-adv-field="other">',
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/features": {
                "json": {
                    "flags": _FLAGS,
                    "beta_sub_flags": ["enable_code_mode", "enable_filesystem_tools"],
                }
            },
            "/api/settings/advanced": {
                "json": {
                    "fields": [
                        {
                            "field": "code_mode_max_duration",
                            "section": "beta_codemode",
                            **_flag(60, "int"),
                        }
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


def test_saved_values_survive_a_reload_of_the_advanced_settings(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        """
        flag('enable_tool_search').click();
        edit(flag('tool_search_max_results'), '7', 'change');
        await wait(10);
        await loadAdvancedSettings();
        shown = [flag('enable_tool_search').checked,
                 flag('tool_search_max_results').value];
        """,
    ) == [True, "7"]


def test_a_control_redrawn_during_its_save_shows_the_saved_value(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        f"""
        reply = async () => {{ await wait(100); {_SAVED} }};
        flag('enable_code_mode').click();
        await loadAdvancedSettings();
        await wait(150);
        shown = [flag('enable_code_mode').checked, duration().disabled];
        """,
    ) == [False, True]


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


@pytest.mark.parametrize(
    ("field", "values", "replies", "expected"),
    [
        ("enable_strict_mandatory_bps", [True], [_REFUSED], False),
        ("tool_search_max_results", [999], [_REFUSED], 5),
        ("enable_filesystem_tools", [False, True], [_REFUSED, _REFUSED], True),
        ("enable_tool_search", [True, False], [_REFUSED, _REFUSED], False),
        ("enable_tool_search", [True, False], [_SAVED, _REFUSED], True),
        ("tool_search_max_results", [999, 7], [_REFUSED, _SAVED], 7),
        ("tool_search_max_results", [7, 999], [_SAVED, _REFUSED], 7),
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


@pytest.mark.parametrize(
    ("field", "server_holds", "expected"),
    [
        # Without a re-read the toggle goes back and the rows stay.
        ("enable_filesystem_tools", None, [True, "Could not confirm", False, 0]),
        (
            "enable_filesystem_tools",
            False,
            [False, "Saved. Restart required.", True, 0],
        ),
        ("enable_tool_security_policies", True, [True, "Saved.", False, 1]),
    ],
    ids=["unknown", "landed", "landed-live"],
)
def test_a_save_without_an_answer_reports_what_the_server_holds(
    field: str, server_holds: bool | None, expected: list, settings_script: str
) -> None:
    checked, toast, banner, policy_loads = _run(
        settings_script,
        f"""
        let policyLoads = 0;
        loadPolicyState = async () => {{ policyLoads += 1; }};
        window.fetch = globalThis.fetch = async (url, init) => {{
          if (init && init.method === 'POST') throw new Error('offline');
          const held = {json.dumps(server_holds)};
          if (held === null) throw new Error('offline');
          return answer(200, {{flags: {{'{field}': {{value: held}}}}}});
        }};
        flag('{field}').click();
        await wait(20);
        shown = [flag('{field}').checked,
                 document.querySelector('.ha-toast-msg').textContent,
                 document.getElementById('restartNotice').classList.contains('show'),
                 policyLoads];
        """,
    )
    assert [checked, banner, policy_loads] == [expected[0], *expected[2:]]
    assert toast.startswith(expected[1])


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
    ],
    ids=["failed", "rejected"],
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
)
def test_paths_typed_during_a_save_stay(
    rejected: str, message: str, settings_script: str
) -> None:
    assert _run(
        settings_script,
        f"""
        {_SAVE_PATHS}
        edit(editor(), 'www\\ntyped', 'input');
        release(200, {{success: true, paths: ['www'], rejected: {rejected}}});
        await wait(10);
        shown = [editor().value, status().textContent, button().disabled];
        await loadAdvancedSettings();
        shown.push(editor().value);
        """,
    ) == ["www\ntyped", message, False, "www\ntyped"]
