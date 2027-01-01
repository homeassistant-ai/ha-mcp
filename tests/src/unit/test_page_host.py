"""The page host: a frontend page shown outside a browser, and what it may send."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import ClassVar

import pytest
from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools import page_host
from custom_components.ha_mcp_tools.card_page import PAGE_MEMORY
from custom_components.ha_mcp_tools.page_host import (
    CoreAnswers,
    HostedPage,
    PageReader,
    SharedPage,
    nothing_asked,
    shared_page,
)
from custom_components.ha_mcp_tools.search_page import GROUP_SOURCE

from ._card_definitions_core import real_definitions

# A dialog of the frontend that shows without asking Core anything.
_DIALOG_SOURCE = "src/panels/lovelace/editor/hui-dialog-save-config.ts"
_SHOWN = {"states": {}, "config": {"components": []}, "language": "en"}
_PAGE_JS = """
var __kept = null, __late = null;
function __keep() { __kept = __hassOfPage.callWS; }
function __askLate() {
  __kept({ type: 'ping' }).then(
    function () { __late = 'answered'; }, function (error) { __late = error.code; });
}
function __lateAnswer() { return __late; }
function __askOnATimer() {
  setTimeout(function () { __kept({ type: 'ping' }).then(null, function () {}); }, 0);
}
function __pick(p) {
  return typeof __export(p.module, function () { return p.every; });
}
"""
_FIRST_JS = """
var __ran = false, __filled = null;
function __standIn() {
  __refused.push('refused to the first');
  globalThis.setTimeout = function () { return 0; };
}
function __onATimer() { setTimeout(function () { __ran = true; }, 0); }
function __timerRan() { return __ran; }
function __fill(bytes) { __filled = new Uint8Array(bytes).fill(1); }
"""


@pytest.fixture
def page() -> Iterator[HostedPage]:
    """A page of the installed frontend with the dialog's and the group module."""
    hosted = HostedPage(real_definitions(), _DIALOG_SOURCE, GROUP_SOURCE)
    try:
        hosted.load(_PAGE_JS)
        yield hosted
    finally:
        hosted.close()


def test_a_page_that_is_no_longer_shown_sends_nothing(page: HostedPage) -> None:
    """A request the page left behind makes later is neither answered for the
    next caller nor kept as part of the next page's action."""
    asked: list[str] = []

    def answer(sent: str) -> str:
        asked.append(json.loads(sent)["type"])
        return nothing_asked(sent)

    page.show("hui-dialog-save-config", _SHOWN, answer)
    page.call("__keep")
    page.show("hui-dialog-save-config", _SHOWN, answer)
    before = list(asked)

    page.call("__askLate")
    page.settle()

    assert page.call("__lateAnswer") == "not_sent"
    assert asked == before


def test_a_request_due_while_the_next_page_is_shown_is_not_the_next_callers(
    page: HostedPage,
) -> None:
    """A timer of the page left runs while the next one is made ready: what it
    asks then is not answered through the next caller's connection."""
    first: list[str] = []
    second: list[str] = []

    def recorded(asked: list[str]) -> Callable[[str], str]:
        def answer(sent: str) -> str:
            asked.append(json.loads(sent)["type"])
            return nothing_asked(sent)

        return answer

    page.show("hui-dialog-save-config", _SHOWN, recorded(first))
    page.call("__keep")
    page.call("__askOnATimer")
    # Other texts than the page left had: the page settles while it gets them.
    texts = {"ui.common.cancel": "Cancel"}
    page.show("hui-dialog-save-config", _SHOWN, recorded(second), texts)
    page.settle()

    assert "ping" not in first + second


@pytest.mark.parametrize(("every", "matches"), [(False, "0"), (True, r"[2-9]\d*")])
def test_an_export_no_one_or_several_answer_for_is_an_error(
    page: HostedPage, every: bool, matches: str
) -> None:
    """One picked among several would be a guess at which the rule is."""
    with pytest.raises(ValueError, match=rf"\({matches} matches\)"):
        page.call("__pick", {"module": page.module(GROUP_SOURCE), "every": every})


def test_an_element_a_page_does_not_show_is_an_error(page: HostedPage) -> None:
    page.show("hui-dialog-save-config", _SHOWN, nothing_asked)

    with pytest.raises(ValueError, match="shows no ha-no-such-element"):
        page.handed("ha-no-such-element", "data")


class _First(PageReader):
    """A reader that stands in for the page's timers, as the updates' does."""

    def __init__(self, page: HostedPage) -> None:
        super().__init__(page, _DIALOG_SOURCE, script=_FIRST_JS)


@pytest.fixture
def shared() -> Iterator[SharedPage]:
    page = shared_page(real_definitions())
    try:
        yield page
    finally:
        page.release()


def test_a_reader_finds_nothing_of_the_one_before(shared: SharedPage) -> None:
    """One that ran out of time leaves its page as it was: the next tool would
    wait for timers that never run, or fail on a refusal or an unanswered
    command that is not its own."""

    class Caller:
        unanswered: ClassVar[list[str]] = []

        def __call__(self, sent: str) -> str:
            return nothing_asked(sent)

    def runs_out_of_time(first: _First) -> None:
        first.page.show("hui-dialog-save-config", _SHOWN, Caller())
        first.page.call("__standIn")
        Caller.unanswered.append("repairs/list_issues")
        first.page.settle()

    def next_one(second: PageReader) -> tuple[HostedPage, list[str], bool]:
        page = second.page
        page.call("__onATimer")
        page.settle()
        return page, page.call("__refusals"), page.call("__timerRan")

    used = shared.use(_First, time.monotonic() + 60, lambda first: first.page)
    with pytest.raises(TimeoutError, match="repairs/list_issues"):
        shared.use(_First, time.monotonic() + 60, runs_out_of_time)
    page, refusals, ran = shared.use(PageReader, time.monotonic() + 60, next_one)

    assert page is used
    assert (refusals, ran) == ([], True)


def test_a_page_a_reader_filled_is_made_again_for_the_next(shared: SharedPage) -> None:
    """The next one would run out of memory on what this one left."""

    def fill(first: _First) -> HostedPage:
        first.page.call("__fill", PAGE_MEMORY * 6 // 10)
        return first.page

    filled = shared.use(_First, time.monotonic() + 60, fill)
    after = shared.use(PageReader, time.monotonic() + 60, lambda reader: reader.page)

    assert after is not filled


def test_a_run_a_used_page_has_no_room_for_gets_a_new_page(shared: SharedPage) -> None:
    """A search over a large install failed once, on a page the tools before it
    had filled to just below where it is made again."""

    def fill(part: int) -> Callable[[_First], HostedPage]:
        def run(first: _First) -> HostedPage:
            first.page.call("__fill", PAGE_MEMORY * part // 10)
            return first.page

        return run

    used = shared.use(_First, time.monotonic() + 60, fill(3))
    kept = shared.use(_First, time.monotonic() + 60, lambda first: first.page)
    answered = shared.use(_First, time.monotonic() + 60, fill(6))

    assert kept is used
    assert answered is not used


def test_a_run_that_fails_on_a_new_page_is_not_run_again(shared: SharedPage) -> None:
    runs = []

    def refused(reader: PageReader) -> None:
        runs.append(reader.page)
        raise ValueError("Core refused it")

    with pytest.raises(ValueError, match="Core refused it"):
        shared.use(PageReader, time.monotonic() + 60, refused)

    assert len(runs) == 1


def test_no_reader_defines_a_name_of_another() -> None:
    """The scripts of all readers run on one page: the later one would replace
    the other's function."""
    defined: dict[str, str] = {}
    for path in sorted(Path(page_host.__file__).parent.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "PageReader" not in source:
            continue
        names = re.findall(r"^function (__\w+)", source, re.MULTILINE)
        for declared in re.findall(r"^var (.*)", source, re.MULTILINE):
            names += re.findall(r"(?:^|, )(__\w+)", declared)
        assert not {n: defined[n] for n in names if n in defined}, path.name
        defined.update(dict.fromkeys(names, path.name))
    assert len(set(defined.values())) > 5


async def test_a_closed_connection_sends_core_nothing(
    hass: HomeAssistant, hass_admin_user: User
) -> None:
    """A page can outlast its caller, who closed the connection on answering."""
    assert await async_setup_component(hass, "websocket_api", {})
    answers = CoreAnswers(hass, hass_admin_user)
    command = json.dumps({"type": "get_config"})

    first = await hass.async_add_executor_job(answers, command)
    answers.close()
    after = await hass.async_add_executor_job(answers, command)

    assert json.loads(first)["result"]["language"] == hass.config.language
    assert after == "null"
