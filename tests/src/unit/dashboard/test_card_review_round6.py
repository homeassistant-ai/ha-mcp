"""Regressions reported by Patch76 and reproduced on embedded HA 2026.10.

The card index runs on the installed frontend, the index build on a real
``hass``, and custom cards through their real QuickJS sandbox.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import card_page

from .._card_definitions_core import (
    CardIndex,
    assert_described_without_a_form,
    card_source,
    cc,
    cd,
    constrained_core,
    not_in_the_editor,
)
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import custom_cards as custom_cards
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import page_cards as page_cards


def _write_card(path: Path, source: str) -> Path:
    path.write_text(source, encoding="utf-8")
    return path


def _editor_not_checked(where: str) -> str:
    return (
        f"{where}: the card's visual editor was not checked: "
        "it did not answer in the dashboard page"
    )


def _custom_warnings(
    definitions: cd.CardDefinitions, custom_cards: cc.CustomCards, tags: list[str]
) -> list[str]:
    """What a dashboard save says about one custom card per tag."""
    cards = [{"type": f"custom:{tag}", "entities": 5} for tag in tags]
    return definitions.validate({"views": [{"cards": cards}]}, custom_cards)


@pytest.mark.parametrize("failure", ["runtime", "index"])
async def test_failed_initialization_retries_after_cooldown(
    hass: HomeAssistant,
    card_index: CardIndex,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """A card index that failed to start is not rebuilt on every request; once
    the cooldown ends, concurrent callers share one new build."""
    with ExitStack() as failing:
        if failure == "runtime":
            # Home Assistant pins another QuickJS provider: the real check refuses.
            failing.enter_context(
                constrained_core(monkeypatch, tmp_path, "quickjs-ng==0.0.0\n")
            )
        else:
            card_index.frontend.without_cards()

        assert await cd.async_get_definitions(hass) is None
        assert await cd.async_get_definitions(hass) is None
        card_index.runtime.assert_awaited_once()

    card_index.frontend.readable()
    monkeypatch.setattr(cd, "BUILD_RETRY_SECONDS", 0)
    first, second = await asyncio.gather(
        cd.async_get_definitions(hass), cd.async_get_definitions(hass)
    )

    assert first is not None
    assert second is first
    assert card_index.runtime.await_count == 2
    assert await cd.async_get_definitions(hass) is first
    assert card_index.runtime.await_count == 2


_BROKEN_EDITORS = {
    "throws": "static getConfigElement() { throw new Error('editor unavailable'); }",
    "never_returns": "static getConfigElement() { while (true) {} }",
}


@pytest.fixture(params=sorted(_BROKEN_EDITORS))
def broken_editor_card(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    custom_cards: cc.CustomCards,
    page_cards: cc.CustomCards,
) -> str:
    """The tag of a loaded custom card whose editor cannot be prepared (the
    fixture's param says how)."""
    path = _write_card(
        tmp_path / "test-card.js",
        card_source(
            "test-card",
            "setConfig(c) {if (!c.entity) throw new Error('needs an entity');}",
            _BROKEN_EDITORS[request.param],
        ),
    )
    custom_cards.refresh([path])
    page_cards.refresh([path])
    return "test-card"


@pytest.mark.usefixtures("fresh_card_state")
def test_editor_failure_does_not_hide_card_verdict(
    request: pytest.FixtureRequest,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    broken_editor_card: str,
) -> None:
    """The dashboard creates the card without its editor, so a broken editor
    changes nothing about the card's own verdict. An editor that throws or
    never returns is named, since its warnings were not read; one that throws
    with the frontend's own text for it."""
    cards = [
        {"type": f"custom:{broken_editor_card}"},
        {"type": f"custom:{broken_editor_card}", "entity": "light.test"},
    ]

    warnings = definitions.validate({"views": [{"cards": cards}]}, page_cards)

    verdict = f"views[0].cards[0] (custom:{broken_editor_card}): needs an entity"
    if request.node.callspec.params["broken_editor_card"] == "throws":
        # The card that failed shows its error card: its editor adds nothing.
        assert warnings == [
            verdict,
            (
                f"views[0].cards[1] (custom:{broken_editor_card}): the card's visual "
                "editor was not checked: it did not load (editor unavailable)"
            ),
        ]
    else:
        assert warnings == [
            verdict,
            _editor_not_checked(
                f"custom:{broken_editor_card} (2 cards; first at views[0].cards[0])"
            ),
        ]


def test_missing_custom_form_has_no_field_coverage_claim(
    custom_cards: cc.CustomCards, broken_editor_card: str
) -> None:
    assert_described_without_a_form(custom_cards.describe(broken_editor_card))


@pytest.mark.usefixtures("fresh_card_state")
def test_a_looping_card_is_cut_off_and_later_cards_are_still_checked(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A card whose ``setConfig`` never returns loses only its own check, once:
    the card after it still gets its verdict, and the save counts every card of
    that type it could not check."""
    monkeypatch.setattr(card_page, "CALL_SECONDS", 0.2)
    source = card_source("looping-card", "setConfig() {while (true) {}}") + card_source(
        "slow-card", "setConfig() {throw new Error('slow verdict');}"
    )
    page_cards.refresh([_write_card(tmp_path / "cards.js", source)])
    cards = [
        {"type": "custom:looping-card"},
        {"type": "custom:slow-card"},
        {"type": "custom:looping-card"},
    ]

    warnings = definitions.validate({"views": [{"cards": cards}]}, page_cards)

    assert warnings == [
        "views[0].cards[1] (custom:slow-card): slow verdict",
        (
            "2 cards not checked: they did not answer in the dashboard page "
            "(first at views[0].cards[0])"
        ),
    ]


@pytest.mark.usefixtures("fresh_card_state")
def test_a_cards_runaway_timer_cannot_hold_a_later_save(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Card code never runs without the page's time limit: a timer a card left
    behind on the page does not run, unbounded, during the next save."""
    monkeypatch.setattr(card_page, "CALL_SECONDS", 0.2)
    source = card_source(
        "timer-card", "setConfig() {setTimeout(function () {while (true) {}});}"
    )
    page_cards.refresh([_write_card(tmp_path / "card.js", source)])
    cards = [
        {"type": "custom:timer-card"},
        {"type": "calendar", "entities": ["calendar.x"]},
    ]

    for _ in range(2):
        assert definitions.validate({"views": [{"cards": cards}]}, page_cards) == []


@pytest.mark.usefixtures("fresh_card_state")
def test_a_resources_polling_timer_does_not_hold_the_page_for_its_settle_time(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A resource whose timer schedules itself again (a polling loop) is not
    run for all of the page's settle time when the page loads it, which a save
    waits for. The card reports how often the timer ran."""
    source = (
        "globalThis.rounds = 0;"
        "(function poll() { globalThis.rounds++; setTimeout(poll); })();\n"
    ) + card_source(
        "poll-card", "setConfig() {throw new Error('rounds ' + globalThis.rounds);}"
    )
    page_cards.refresh([_write_card(tmp_path / "card.js", source)])

    [warning] = _custom_warnings(definitions, page_cards, ["poll-card"])

    # Run for the whole settle time, the timer runs tens of thousands of times.
    assert int(warning.rsplit(" ", 1)[1]) < 1000, warning


@pytest.mark.usefixtures("fresh_card_state")
def test_looping_editors_do_not_exhaust_the_custom_save_budget(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """Editors that never return are cut off at their own short limit: every
    card is still checked, and the save names the editors it could not read."""
    tags = ["a-loop-card", "b-loop-card", "c-loop-card"]
    source = "".join(
        card_source(
            tag,
            "setConfig() {throw new Error('card verdict');}",
            "static getConfigElement() {while (true) {}}",
        )
        for tag in tags
    )
    page_cards.refresh([_write_card(tmp_path / "cards.js", source)])

    warnings = _custom_warnings(definitions, page_cards, tags)

    assert warnings == [
        *(
            f"views[0].cards[{i}] (custom:{tag}): card verdict"
            for i, tag in enumerate(tags)
        ),
        *(
            _editor_not_checked(f"views[0].cards[{i}] (custom:{tag})")
            for i, tag in enumerate(tags)
        ),
    ]


def test_synchronous_editor_form_does_not_drain_unrelated_timers(
    tmp_path: Path, custom_cards: cc.CustomCards
) -> None:
    """The editor of a card whose form is ready at once is not waited on, so a
    timer some other code scheduled (here one that never finishes) does not
    make the form unavailable."""
    source = card_source(
        "sync-editor-card",
        "static getConfigForm() {return {schema: [{name: 'entity', selector: {entity: {}}}]};}",
        "static getConfigElement() {setTimeout(() => {while (true) {}});"
        " return {setConfig() {}};}",
    )
    custom_cards.refresh([_write_card(tmp_path / "card.js", source)])

    described = custom_cards.describe("sync-editor-card")

    assert described is not None
    assert described["fields"] == [{"name": "entity", "selector": {"entity": {}}}]


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize(
    ("body", "error"),
    [
        pytest.param(
            "throw new TypeError('entity must be a string')", "TypeError", id="thrown"
        ),
        pytest.param("c.entities.map(x => x)", "TypeError", id="not a function"),
        pytest.param("this.animate()", "TypeError", id="browser api"),
        pytest.param("new BroadcastChannel('x')", "ReferenceError", id="missing api"),
    ],
)
def test_type_errors_are_inconclusive_instead_of_silently_discarded(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    body: str,
    error: str,
) -> None:
    """What a card throws where the page is not a browser (a TypeError, or a
    browser API the page lacks) is reported as inconclusive, not dropped."""
    source = card_source("type-error-card", f"setConfig(c) {{{body}}}")
    page_cards.refresh([_write_card(tmp_path / "card.js", source)])

    [warning] = _custom_warnings(definitions, page_cards, ["type-error-card"])

    assert warning.startswith("views[0].cards[0] (custom:type-error-card): ")
    assert f"configuration check inconclusive ({error}: " in warning
    assert "does not establish invalid configuration" in warning
    if body.startswith("throw"):
        assert "entity must be a string" in warning


@pytest.mark.parametrize(
    ("grown", "reason"),
    [
        pytest.param(b";" * 65, "source size limit", id="one byte over"),
        pytest.param(
            ("é" * 33).encode(), "source size limit", id="over in bytes, not characters"
        ),
        pytest.param(b";" * 64, None, id="exactly at the limit"),
    ],
)
def test_source_growth_after_stat_is_bounded_before_runtime_creation(
    tmp_path: Path,
    custom_cards: cc.CustomCards,
    monkeypatch: pytest.MonkeyPatch,
    grown: bytes,
    reason: str | None,
) -> None:
    """A file that grows between being measured and being read is still held
    to the size limit; one that stays within it loads."""
    path = tmp_path / "growing-card.js"
    path.write_bytes(b";")
    monkeypatch.setattr(cc, "MAX_SOURCE_BYTES", 64)
    measured = Path.stat

    def stat_then_grow(self: Path, **kwargs: Any) -> os.stat_result:
        result = measured(self, **kwargs)
        if self == path:
            path.write_bytes(grown)
        return result

    with monkeypatch.context() as racing:
        racing.setattr(Path, "stat", stat_then_grow)
        custom_cards.refresh([path])

    skipped = [{"resource": str(path), "reason": reason}] if reason else []
    assert custom_cards.status() == {
        "state": "partial" if reason else "ready",
        "resources": skipped,
    }


@pytest.mark.parametrize(
    ("card_type", "key", "other"),
    [
        # Options the installed frontend's editor does not list, beside a similar
        # one it does: the frontend's ``show_camera`` and ``item_tap_action``.
        ("area", "show_name", "show_camera"),
        ("todo-list", "tap_action", "item_tap_action"),
    ],
)
def test_advice_does_not_rename_options_with_different_semantics(
    definitions: cd.CardDefinitions,
    page_cards: cc.CustomCards,
    card_type: str,
    key: str,
    other: str,
) -> None:
    """An option the editor does not take is reported as the editor says, even
    when the editor takes a similarly named option that means something else."""
    cards = [{"type": card_type, key: "x"}, {"type": card_type, other: "x"}]

    warnings = definitions.validate({"views": [{"cards": cards}]}, page_cards)

    assert [w for w in warnings if not_in_the_editor(key) in w] == [
        f"views[0].cards[0] ({card_type}): {not_in_the_editor(key)}"
    ]
    assert not [w for w in warnings if not_in_the_editor(other) in w]


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize(
    ("editor", "every_frontend"),
    [
        ("static getConfigElement() { throw new Error('exploded'); }", True),
        ("static getConfigEditor() { throw new Error('exploded'); }", False),
        (
            "static getConfigEditor() { return Promise.reject(new Error('exploded')); }",
            False,
        ),
    ],
    ids=["element-throws", "editor-throws", "editor-rejects"],
)
def test_what_a_cards_editor_getter_throws_is_named(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    editor: str,
    every_frontend: bool,
) -> None:
    """Thrown at once or through its promise. A frontend that knows no
    ``getConfigEditor`` never calls it, and has nothing to say of the card."""
    source = card_source("throwing-editor-card", f"setConfig(c) {{}} {editor}")
    page_cards.refresh([_write_card(tmp_path / "card.js", source)])

    warnings = _custom_warnings(definitions, page_cards, ["throwing-editor-card"])

    said = (
        "views[0].cards[0] (custom:throwing-editor-card): the card's visual "
        "editor was not checked: it did not load (exploded)"
    )
    assert warnings == [said] or (not every_frontend and warnings == [])
