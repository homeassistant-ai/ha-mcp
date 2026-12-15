"""What the dashboard page gives the cards it checks, beyond the frontend's
card creation: Home Assistant's states, a browser's console, and room in the
describe sandboxes for the dashboard's own card files (#3407).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools import card_runtime

from .._card_definitions_core import (
    CardIndex,
    InstallCustomCard,
    card_file,
    card_source,
    cc,
    cd,
    not_in_the_editor,
)
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import custom_cards as custom_cards
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import installed_custom_card as installed_custom_card
from .._card_definitions_core import page_cards as page_cards

_PER_CARD = 16 * 1024 * 1024  # one describe sandbox's heap allowance in these tests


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


# --- room for the dashboard's own card files -----------------------------------


async def test_the_frontends_extra_modules_leave_the_describe_sandboxes_to_the_dashboard(
    hass: HomeAssistant,
    installed_custom_card: InstallCustomCard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local ``extra_module_url`` file runs first on the page, but it does
    not take a describe sandbox from a dashboard resource."""
    monkeypatch.setattr(cc, "BUNDLE_MEMORY", _PER_CARD)
    monkeypatch.setattr(cc, "TOTAL_MEMORY", _PER_CARD * 2)
    www = Path(hass.config.path("www"))
    await hass.async_add_executor_job(lambda: www.mkdir(parents=True, exist_ok=True))
    await hass.async_add_executor_job(card_file, www / "extra-card.js", "extra-card")
    frontend = {"frontend": {"extra_module_url": ["/local/extra-card.js"]}}
    assert await async_setup_component(hass, "frontend", frontend)
    await installed_custom_card("a-card")
    await installed_custom_card("b-card")

    custom = await cc.async_get_custom_cards(hass, timeout=10)

    assert custom is not None
    assert custom.describe("a-card") is not None
    assert custom.describe("b-card") is not None
    assert custom.status()["resources"] == [
        {"resource": str(www / "extra-card.js"), "reason": "memory limit"}
    ]


def test_a_new_dashboard_card_takes_an_extra_modules_sandbox(
    tmp_path: Path, custom_cards: cc.CustomCards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cc, "BUNDLE_MEMORY", _PER_CARD)
    monkeypatch.setattr(cc, "TOTAL_MEMORY", _PER_CARD * 2)
    extra, first, second = (
        card_file(tmp_path / f"{tag}.js", tag)
        for tag in ("extra-card", "a-card", "b-card")
    )
    custom_cards.refresh([extra, first], extras={extra})
    assert custom_cards.describe("extra-card") is not None

    custom_cards.refresh([extra, first, second], extras={extra})

    assert custom_cards.describe("b-card") is not None
    assert custom_cards.describe("extra-card") is None
    assert custom_cards.status()["resources"] == [
        {"resource": str(extra), "reason": "memory limit"}
    ]


# --- time for the built-in editors to load -------------------------------------


class _SlowBoard:
    """``time`` for the page's job loop: the first job after the editors start
    loading takes ``seconds`` (the clock editor's time zone list on a slow
    board)."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._late = 0.0
        self.loading = False

    def monotonic(self) -> float:
        return time.monotonic() + self._late

    def job_ran(self) -> None:
        if self.loading:
            self._late += self._seconds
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
