"""What the dashboard page gives the cards it checks, beyond the frontend's
card creation: Home Assistant's states and a browser's console (#3407).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools import card_runtime

from .._card_definitions_core import (
    CardIndex,
    card_source,
    cc,
    cd,
    not_in_the_editor,
)
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import page_cards as page_cards


def _views(*cards: dict[str, Any]) -> dict[str, Any]:
    return {"views": [{"cards": list(cards)}]}


# --- Home Assistant's states ---------------------------------------------------


async def test_a_card_editor_reads_its_entitys_state(
    hass: HomeAssistant, card_index: CardIndex
) -> None:
    """The frontend's weather-forecast editor reads its entity's state object
    from ``hass.states`` when it takes a config: a valid card gets no notice,
    and a key the editor does not take is still reported."""
    assert await async_setup_component(hass, "lovelace", {})
    hass.states.async_set("weather.home", "sunny", {"supported_features": 3})
    card = {"type": "weather-forecast", "entity": "weather.home"}

    valid = await cd.async_card_warnings(hass, _views(card))
    misspelt = await cd.async_card_warnings(hass, _views({**card, "colour": "red"}))

    assert valid == []
    assert misspelt == [
        f"views[0].cards[0] (weather-forecast): {not_in_the_editor('colour')}"
    ]


@pytest.mark.usefixtures("fresh_card_state")
def test_a_custom_editor_can_list_the_states(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    path = tmp_path / "states.js"
    path.write_text(
        card_source(
            "states-card-editor",
            "setConfig(c) { this.known = Object.keys(this.hass.states); }",
        )
        + card_source(
            "states-card",
            "setConfig(c) {}",
            "static getConfigElement() { return document.createElement('states-card-editor'); }",
        ),
        encoding="utf-8",
    )
    page_cards.refresh([path])

    assert (
        definitions.validate(_views({"type": "custom:states-card"}), page_cards) == []
    )


# --- a browser's console -------------------------------------------------------


@pytest.mark.usefixtures("fresh_card_state")
def test_a_resource_that_groups_its_console_output_loads(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """auto-entities prints its version in a console group once its card is
    defined. A page without ``console.groupCollapsed`` counted it as not
    loaded, and then no undefined custom card was called missing."""
    path = tmp_path / "grouped.js"
    path.write_text(
        card_source("grouped-card", "setConfig(c) {}")
        + "console.groupCollapsed('grouped-card'); console.groupEnd();\n",
        encoding="utf-8",
    )
    page_cards.refresh([path], {path})

    warnings = definitions.validate(_views({"type": "custom:nope-card"}), page_cards)

    assert warnings == [
        "views[0].cards[0] (custom:nope-card): Custom element doesn't exist: nope-card."
    ]


# --- how a browser defines an element ------------------------------------------


@pytest.mark.usefixtures("fresh_card_state")
def test_a_card_that_sets_itself_up_as_it_is_defined_is_checked(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """LitElement 2, which mini-graph-card uses, reads its properties when the
    browser asks for its ``observedAttributes``: no config of such a card was
    ever checked."""
    path = tmp_path / "lit2.js"
    path.write_text(
        card_source(
            "lit2-card",
            "static get observedAttributes() { this.known = ['entities']; return []; }",
            "attributeChangedCallback() {}",
            "constructor() { super(); this.constructor.known.forEach(() => {}); }",
            "setConfig(c) { if (!c.entities) throw new Error('entities is missing'); }",
        ),
        encoding="utf-8",
    )
    page_cards.refresh([path], {path})
    card = {"type": "custom:lit2-card"}

    warnings = definitions.validate(_views(card, {**card, "entities": []}), page_cards)

    assert warnings == [
        "views[0].cards[0] (custom:lit2-card): entities is missing",
    ]


# --- time for the built-in editors to load -------------------------------------


class _SlowBoard:
    """``time`` for the page's job loop, moved only by the test: the first job
    after the editors start loading takes ``seconds`` (the clock editor's time
    zone list on a slow board)."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._now = 0.0
        self.loading = False

    def monotonic(self) -> float:
        return self._now

    def job_ran(self) -> None:
        if self.loading:
            self._now += self._seconds
            self.loading = False


class _WatchedEngine:
    """A QuickJS function that tells the board when the page starts loading
    its editors and when a job ran."""

    def __init__(self, engine: Any, board: _SlowBoard) -> None:
        self._engine = engine
        self._board = board

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self._board.loading = self._board.loading or args[:1] == ("preload",)
        return self._engine(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._engine, name)
        if name != "execute_pending_job":
            return attribute

        def job() -> Any:
            ran = attribute()
            self._board.job_ran()
            return ran

        return job

    def __delattr__(self, name: str) -> None:
        delattr(self._engine, name)


@pytest.mark.usefixtures("fresh_card_state")
def test_builtin_editors_get_longer_to_load_than_a_resource(
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page whose editors did not load in time is not kept, so every save of
    that dashboard would build it again and none would be checked."""
    import quickjs

    board = _SlowBoard(seconds=15.0)
    function = quickjs.Function
    monkeypatch.setattr(card_runtime, "time", board)
    monkeypatch.setattr(
        quickjs, "Function", lambda *a, **k: _WatchedEngine(function(*a, **k), board)
    )

    warnings = definitions.validate(
        _views({"type": "entity"}, {"type": "clock"}), page_cards
    )

    assert warnings == ["views[0].cards[0] (entity): Entity must be specified"]
