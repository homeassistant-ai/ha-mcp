"""The page host: a frontend page shown outside a browser, and what it may send."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator

import pytest
from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools.page_host import (
    CoreAnswers,
    HostedPage,
    nothing_asked,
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
