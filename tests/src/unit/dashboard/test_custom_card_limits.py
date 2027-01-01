"""Broken installed cards must stay within their resource budgets.

The cards run through the component's public ``CustomCards``.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import card_definitions as cd
from custom_components.ha_mcp_tools import custom_cards as cc

from .._card_definitions_core import InstallCustomCard, card_file
from .._card_definitions_core import custom_cards as custom_cards
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import installed_custom_card as installed_custom_card

_PER_CARD = 16 * 1024 * 1024  # one sandbox's heap allowance in these tests

# What a describe sandbox needs of linkedom to run a card file; the tests that
# need the real DOM take the bundled one.
_DOM = """
globalThis.__linkedom = {
  HTMLElement: class HTMLElement {},
  parseHTML: function () { return {
    document: {}, customElements: {define: function () {}}
  }; }
};
"""


@pytest.mark.parametrize("module", [False, True])
def test_all_quickjs_context_operations_use_the_creating_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: bool
) -> None:
    import quickjs

    context_type = quickjs.Context
    function_type = quickjs.Function
    calls: list[int] = []
    engines: list[Any] = []

    class TrackedContext:
        def __init__(self) -> None:
            calls.append(threading.get_ident())
            self.context = context_type()

        def __getattr__(self, name: str) -> Any:
            method = getattr(self.context, name)

            def tracked(*args: Any) -> Any:
                calls.append(threading.get_ident())
                return method(*args)

            return tracked

    def tracked_function(*args: Any, **kwargs: Any) -> Any:
        engine = function_type(*args, **kwargs)
        engines.append(engine)
        return engine

    monkeypatch.setattr(quickjs, "Context", TrackedContext)
    monkeypatch.setattr(quickjs, "Function", tracked_function)
    source = (
        "globalThis.modeOK = this === "
        + ("undefined;" if module else "globalThis;")
        + ("void import.meta; export " if module else "")
        + "class Card extends HTMLElement {setConfig(c) {}}"
        # Evaluated the other way, the card is never defined.
        + "if (modeOK) customElements.define('a-card', Card);"
    )
    card = tmp_path / "card.js"
    card.write_text(source)
    custom = cc.CustomCards(_DOM)
    custom.refresh([card], {card} if module else set())
    assert custom.describe("a-card") is not None
    # Removing the resource disposes its runtime.
    custom.refresh([])
    (engine,) = engines
    with pytest.raises(RuntimeError, match="shutdown"):
        engine("cards", None)
    assert len(set(calls)) == 1


# ``getConfigElement`` records each editor it builds; the editor's form names
# the record. ``slow-card``'s editor never finishes loading: its timers keep
# rescheduling themselves.
_EDITORS = """
globalThis.__prepared = [];
function editorFor(tag) {
  __prepared.push(tag);
  return { setConfig: function () {},
    render: function () { return [{ name: __prepared.join(','), selector: { text: {} } }]; } };
}
class OneCard extends HTMLElement { setConfig(c) {} static getConfigElement() { return editorFor('one-card'); } }
class TwoCard extends HTMLElement { setConfig(c) {} static getConfigElement() { return editorFor('two-card'); } }
class SlowCard extends HTMLElement {
  setConfig(c) {}
  static getConfigForm() { return { schema: [{ name: 'entity', selector: { entity: {} } }] }; }
  static getConfigElement() {
    return new Promise(function () { (function spin() { setTimeout(spin); })(); });
  }
}
customElements.define('one-card', OneCard);
customElements.define('two-card', TwoCard);
customElements.define('slow-card', SlowCard);
"""


def test_only_requested_editors_are_prepared_and_cached(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cards = tmp_path / "cards.js"
    cards.write_text(_EDITORS)
    custom = cc.CustomCards(_DOM)
    custom.refresh([cards])
    try:
        # Loading prepared no editor, describing prepared only its own, and a
        # second describe reuses it.
        def recorded(tag: str) -> str:
            described = custom.describe(tag)
            assert described is not None
            [field] = described["fields"]
            return str(field["name"])

        assert recorded("one-card") == "one-card"
        assert recorded("one-card") == "one-card"

        # An editor that outlives its budget is stopped and never used.
        with caplog.at_level(logging.DEBUG, logger=cc.__name__):
            described = custom.describe("slow-card")
        assert described is not None
        assert described["fields"] is None
        assert any(
            record.exc_info and record.exc_info[0] is TimeoutError
            for record in caplog.records
        )
        assert recorded("two-card") == "one-card,two-card"
    finally:
        custom.refresh([])


@pytest.fixture
def open_sandboxes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many describe sandboxes were open each time one was made."""
    alive: set[int] = set()
    counts: list[int] = []

    class Counted(cc.CardBundle):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            alive.add(id(self))
            counts.append(len(alive))
            super().__init__(*args, **kwargs)

        def close(self) -> None:
            alive.discard(id(self))
            super().close()

    monkeypatch.setattr(cc, "CardBundle", Counted)
    return counts


def test_every_card_is_described_with_more_files_than_sandboxes(
    tmp_path: Path,
    custom_cards: cc.CustomCards,
    open_sandboxes: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the first four card files of an install could be described. Each
    sandbox counts as all the memory it may take, however little it uses."""
    monkeypatch.setattr(cc, "BUNDLE_MEMORY", _PER_CARD)
    monkeypatch.setattr(cc, "TOTAL_MEMORY", _PER_CARD * 5 // 2)
    tags = [f"card-{i}" for i in range(5)]

    files = [card_file(tmp_path / f"{tag}.js", tag) for tag in tags]
    for path, tag in zip(files, tags, strict=True):
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"(window.customCards ||= []).push({{ type: '{tag}' }});")

    custom_cards.refresh(files)

    assert custom_cards.status() == {"state": "ready", "resources": []}
    assert all(custom_cards.describe(tag) is not None for tag in tags)
    listed = [card["type"] for card in custom_cards.card_types()]
    assert listed == [f"custom:{tag}" for tag in tags]
    assert max(open_sandboxes) == 2


async def test_a_dashboard_save_opens_no_describe_sandbox(
    hass: HomeAssistant,
    installed_custom_card: InstallCustomCard,
    open_sandboxes: list[int],
) -> None:
    """Only the dashboard page checks a save: the sandboxes would take the
    memory and the time of a large install for nothing."""
    await installed_custom_card("a-card", "throw new Error('checked');")

    [notice] = await cd.async_card_warnings(
        hass, {"views": [{"cards": [{"type": "custom:a-card"}]}]}
    )
    assert notice.endswith("checked")
    assert open_sandboxes == []

    custom = await cc.async_get_custom_cards(hass, timeout=10)
    assert custom is not None
    assert custom.describe("a-card") is not None
    assert open_sandboxes == [1]
