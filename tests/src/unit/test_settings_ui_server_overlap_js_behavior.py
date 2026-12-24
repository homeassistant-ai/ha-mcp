"""What the settings page shows when reads and saves of the flags overlap (#3387)."""

from __future__ import annotations

import pytest

from ._settings_ui_server_rows import _LOST, _SERVER, _run

_UNREAD = "extra = {warnings: ['start values']};"


def test_a_save_on_another_tab_outlasts_the_check_after_a_lost_one(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        f"""
        {_SERVER}
        const online = window.fetch;
        window.fetch = globalThis.fetch = async () => {{
          window.fetch = globalThis.fetch = online;
          slow = 40;
          {_LOST}
        }};
        flag('read_only_mode').click();
        await wait(10);
        slow = 0;
        document.getElementById('read-only-mode-toggle').click();
        await wait(60);
        shown = [held.read_only_mode.value, flag('read_only_mode').checked];
        """,
    ) == [True, True]


def test_a_read_asked_for_before_a_save_does_not_undo_it(settings_script: str) -> None:
    assert _run(
        settings_script,
        f"""
        {_SERVER}
        slow = 40;
        const read = loadPolicyState();
        await wait(5);
        flag('enable_tool_search').click();
        await read;
        shown = flag('enable_tool_search').checked;
        """,
    )


def test_an_older_read_does_not_undo_what_a_newer_one_showed(
    settings_script: str,
) -> None:
    """The master is saved in between; its nested toggle has no save of its own."""
    assert _run(
        settings_script,
        f"""
        {_SERVER}
        held.enable_beta_features.value = false;
        held.enable_code_mode.value = false;
        await redraw();
        slow = 40;
        const older = loadPolicyState();
        slow = 0;
        held.enable_code_mode.value = true;
        flag('enable_beta_features').click();
        await wait(20);
        const look = () => [flag('enable_code_mode').checked, duration().disabled];
        shown = [look()];
        await older;
        shown.push(look());
        """,
    ) == [[True, False], [True, False]]


@pytest.mark.parametrize(
    ("read", "older", "newer", "unread"),
    [
        ("loadPolicyState", "", _UNREAD, True),
        ("loadPolicyState", _UNREAD, "extra = {};", False),
        ("loadPolicyState", "rereads = false;", "", False),
        ("loadPolicyState", "rereads = 503;", "", False),
        ("loadPolicyState", "", "rereads = false;", False),
        ("redraw", "", _UNREAD, True),
        ("redraw", _UNREAD, "extra = {};", False),
    ],
    ids=[
        "newer-unread",
        "older-unread",
        "older-offline",
        "older-503",
        "newer-offline",
        "first-newer-unread",
        "first-older-unread",
    ],
)
def test_the_page_keeps_the_newest_answer_about_the_flags(
    read: str, older: str, newer: str, unread: bool, settings_script: str
) -> None:
    """The notice, the Server Settings row and the Tools tab switch agree."""
    assert (
        _run(
            settings_script,
            f"""
        {_SERVER}
        Object.values(held).forEach(f => {{ f.origin = 'addon'; }});
        {older}
        slow = 40;
        const late = {read}();
        slow = 0;
        rereads = true;
        {newer}
        await loadPolicyState();
        await late;
        shown = [
          document.getElementById('settingsFileNotice').classList.contains('show'),
          flag('read_only_mode').indeterminate, !readOnlyState.enabledKnown,
          !policyState.enabledKnown];
        """,
        )
        == [unread] * 4
    )


def test_the_first_read_does_not_hide_a_save_on_another_tab(
    settings_script: str,
) -> None:
    """The first read asks again and is answered before the read after the save."""
    assert (
        _run(
            settings_script,
            f"""
            {_SERVER}
            slow = 60;
            const first = redraw();
            slow = 0;
            await loadPolicyState();
            await wait(20);
            slow = 80;
            const toggle = document.getElementById('read-only-mode-toggle');
            toggle.click();
            await wait(10);
            slow = 0;
            await first;
            await wait(100);
            shown = [
              held.read_only_mode.value, toggle.checked, flag('read_only_mode').checked];
            """,
        )
        == [True] * 3
    )


def test_a_read_asked_for_before_a_lost_save_keeps_the_dash(
    settings_script: str,
) -> None:
    assert _run(
        settings_script,
        f"""
        {_SERVER}
        slow = 40;
        const read = loadPolicyState();
        await wait(5);
        window.fetch = globalThis.fetch = async () => {{ {_LOST} }};
        flag('enable_tool_search').click();
        await wait(60);
        await read;
        shown = flag('enable_tool_search').indeterminate;
        """,
    )
