"""What the Server Settings tab shows after a toggle rebuilt its rows (#3387)."""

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
              el.dispatchEvent(new Event(event));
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


@pytest.mark.parametrize("parent", ["enable_code_mode", "enable_filesystem_tools"])
def test_saved_values_survive_a_rebuild(parent: str, settings_script: str) -> None:
    assert _run(
        settings_script,
        f"""
        flag('enable_tool_search').click();
        edit(flag('tool_search_max_results'), '7', 'change');
        await wait(10);
        flag('{parent}').click();
        shown = [flag('enable_tool_search').checked,
                 flag('tool_search_max_results').value];
        """,
    ) == [True, "7"]


def test_a_flag_saved_on_another_tab_survives_a_rebuild(settings_script: str) -> None:
    assert _run(
        settings_script,
        """
        await saveFeatureFlag('enable_tool_search', true);
        flag('enable_code_mode').click();
        shown = flag('enable_tool_search').checked;
        """,
    )


@pytest.mark.parametrize("saved", [False, True], ids=["pending", "saved"])
def test_a_nested_number_survives_a_rebuild(saved: bool, settings_script: str) -> None:
    # Focus in another advanced field keeps the save from reloading the values.
    assert (
        _run(
            settings_script,
            f"""
            edit(duration(), '120', 'change');
            document.getElementById('other').focus();
            if ({json.dumps(saved)}) await wait(2000);
            flag('enable_filesystem_tools').click();
            shown = duration().value;
            """,
        )
        == "120"
    )


def test_an_edit_during_a_save_is_saved_next(settings_script: str) -> None:
    assert _run(
        settings_script,
        """
        shown = [];
        let release;
        reply = () => new Promise(r => { release = () => r(answer(200, {})); });
        document.getElementById('other').focus();
        edit(duration(), '120', 'change');
        await wait(1000);
        edit(duration(), '180', 'change');
        release();
        await wait(10);
        shown = _advancedDirty;
        """,
    ) == {"code_mode_max_duration": 180}


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("answer(400, {error: {message: 'no'}})", [True, False]),
        # No answer: the server is asked, and it still has the toggle on.
        ("{throw new Error('offline')}", [True, False]),
        ("answer(200, {success: true})", [False, True]),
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
    body = reply if reply.startswith("{") else f"({reply})"
    assert (
        _run(
            settings_script,
            f"""
            reply = async () => {body};
            flag('{parent}').click();
            await wait(10);
            shown = [flag('{parent}').checked,
                     document.querySelector('{nested}').classList.contains('dimmed')];
            """,
        )
        == expected
    )


_SAVE_THEN_FLIP = """
    let release;
    reply = (url) => url.includes('fs-custom-paths')
      ? new Promise(r => { release = (...args) => r(answer(...args)); })
      : Promise.resolve(answer(200, {}));
    button().click();
    flag('enable_code_mode').click();
    shown = [button().disabled, status().textContent];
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
def test_a_paths_save_reports_into_the_rebuilt_editor(
    reply: str, expected: list[str], settings_script: str
) -> None:
    assert _run(
        settings_script,
        f"""
        {_SAVE_THEN_FLIP}
        release({reply});
        await wait(10);
        shown.push(button().disabled, editor().value, status().textContent,
                   status().getAttribute('role'));
        """,
    ) == [True, "Saving…", False, *expected]


@pytest.mark.parametrize("flip", ["", "flag('enable_code_mode').click();"])
def test_paths_typed_during_a_save_stay(flip: str, settings_script: str) -> None:
    assert _run(
        settings_script,
        f"""
        {_SAVE_THEN_FLIP}
        edit(editor(), 'www\\ntyped', 'input');
        shown = [status().textContent];
        release(200, {{success: true, paths: ['www']}});
        await wait(10);
        {flip}
        shown.push(editor().value, status().textContent, button().disabled);
        """,
    ) == ["Saving…", "www\ntyped", "", False]


def test_typing_after_a_save_clears_its_result(settings_script: str) -> None:
    assert _run(
        settings_script,
        """
        reply = async () => answer(200, {success: true, paths: ['www']});
        button().click();
        await wait(10);
        shown = [status().textContent];
        edit(editor(), 'www\\ntyped', 'input');
        shown.push(status().textContent);
        """,
    ) == ["Saved.", ""]
