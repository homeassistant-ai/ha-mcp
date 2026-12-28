"""Broken installed cards must stay within their resource budgets.

The cards run through the component's public ``CustomCards``.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import pytest

from custom_components.ha_mcp_tools import custom_cards as cc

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
