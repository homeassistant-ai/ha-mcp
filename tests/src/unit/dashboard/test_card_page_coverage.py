"""What a dashboard save checks on the dashboard page, and what it says it
could not check (#3407).

Cards run on the installed frontend's own card creation over the bundled
linkedom; the saves run on a real ``hass`` whose dashboard resources
and frontend name the card files.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.ha_mcp_tools import card_page

from .._card_definitions_core import (
    CardIndex,
    InstallCustomCard,
    card_file,
    card_source,
    cc,
    cd,
    counted_context_calls,
    kept_memory,
    real_dom,
)
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import installed_custom_card as installed_custom_card
from .._card_definitions_core import page_cards as page_cards
from .._card_definitions_core import stalled_card_refresh as stalled_card_refresh
from .._component_core import ws_result


def _views(*cards: dict[str, Any]) -> dict[str, Any]:
    return {"views": [{"cards": list(cards)}]}


# Hands each card editor a copy of the card's config, as card-mod does.
COPIES_CONFIGS = """
const editor = customElements.get('hui-card-element-editor').prototype;
const get = editor.getConfigElement;
editor.getConfigElement = async function () {
  const element = await get.apply(this, arguments);
  const set = element.setConfig;
  element.setConfig = function (config) {
    return set.call(this, JSON.parse(JSON.stringify(config)));
  };
  return element;
};
"""


@pytest.mark.usefixtures("fresh_card_state")
def test_card_editors_are_checked_beside_card_mod(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """With card-mod installed no editor of any card ever answered."""
    patch = tmp_path / "card-mod.js"
    patch.write_text(COPIES_CONFIGS, encoding="utf-8")
    tile = {"type": "tile", "entity": "light.a"}

    page_cards.refresh([patch])

    [notice] = definitions.validate(_views(tile, tile | {"nope": 1}), page_cards)
    assert notice.startswith("views[0].cards[1] (tile)") and "nope" in notice


# --- what a save says it could not check -------------------------------------


async def test_a_card_a_remote_resource_may_define_is_not_called_missing(
    hass: HomeAssistant,
    card_index: CardIndex,
    installed_custom_card: InstallCustomCard,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """A resource served from elsewhere never runs on the page, so a card it
    may define is not called missing: the save names that resource."""
    await installed_custom_card("local-card")
    remote = "https://cdn.example.com/remote-card.js"
    ws = await hass_ws_client(hass)
    await ws_result(ws, "lovelace/resources/create", res_type="module", url=remote)

    [notice] = await cd.async_card_warnings(
        hass, _views({"type": "custom:remote-card"})
    )

    assert "doesn't exist" not in notice
    assert notice.startswith("1 custom card not checked (first at views[0].cards[0])")
    assert f"{remote} (only local JavaScript resources can be inspected)" in notice


async def test_a_card_from_the_frontends_extra_modules_is_checked(
    hass: HomeAssistant, card_index: CardIndex
) -> None:
    """The browser loads the frontend's ``extra_module_url`` files before the
    dashboard: a card one defines is checked, not called missing."""
    www = Path(hass.config.path("www"))

    def write() -> None:
        www.mkdir(parents=True, exist_ok=True)
        card_file(
            www / "extra-card.js", "extra-card", "throw new Error('extra verdict');"
        )

    await hass.async_add_executor_job(write)
    frontend = {"frontend": {"extra_module_url": ["/local/extra-card.js"]}}
    assert await async_setup_component(hass, "frontend", frontend)

    warnings = await cd.async_card_warnings(hass, _views({"type": "custom:extra-card"}))

    assert warnings == ["views[0].cards[0] (custom:extra-card): extra verdict"]


async def test_a_save_while_card_checking_starts_says_to_save_again(
    hass: HomeAssistant,
    card_index: CardIndex,
    stalled_card_refresh: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await cd.async_get_definitions(hass, timeout=10) is not None
    monkeypatch.setattr(cd, "CUSTOM_WAIT_SECONDS", 0.05)

    [notice] = await cd.async_card_warnings(hass, _views({"type": "tile"}))

    assert "not checked" in notice and "try the save again" in notice


async def test_a_save_says_when_its_cards_cannot_be_checked(
    hass: HomeAssistant, card_index: CardIndex
) -> None:
    """Without the frontend's card definitions the save says its cards were
    not checked; a dashboard without cards has nothing to say."""
    card_index.frontend.unreadable()

    [notice] = await cd.async_card_warnings(hass, _views({"type": "tile"}))

    assert "not checked" in notice and "unavailable" in notice
    assert await cd.async_card_warnings(hass, {"views": [{"cards": []}]}) == []


# --- the page a save reuses ------------------------------------------------------


@pytest.mark.usefixtures("fresh_card_state")
def test_a_stack_with_an_undefined_custom_child_does_not_stop_the_page(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    """The frontend waits for an undefined custom card to be defined before it
    rebuilds it; a wait that settled at once rebuilt it without end and ran the
    page out of memory, so the cards after it, and later saves, went unchecked."""
    config = _views(
        {"type": "vertical-stack", "cards": [{"type": "custom:not-here"}]},
        {"type": "entity"},
    )

    for _ in range(2):
        warnings = definitions.validate(config, page_cards)
        assert "views[0].cards[1] (entity): Entity must be specified" in warnings
        assert not [w for w in warnings if "did not answer" in w], warnings


@pytest.mark.usefixtures("fresh_card_state")
def test_a_changed_resource_file_gets_a_fresh_verdict(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    path = card_file(tmp_path / "card.js", "versioned-card", "throw new Error('one');")
    page_cards.refresh([path])
    config = _views({"type": "custom:versioned-card"})
    assert definitions.validate(config, page_cards) == [
        "views[0].cards[0] (custom:versioned-card): one"
    ]

    card_file(path, "versioned-card", "throw new Error('two');")
    stamp = path.stat().st_mtime + 1
    os.utime(path, (stamp, stamp))

    assert definitions.validate(config, page_cards) == [
        "views[0].cards[0] (custom:versioned-card): two"
    ]


@pytest.mark.usefixtures("fresh_card_state")
def test_a_resource_registered_again_as_a_module_gets_a_fresh_verdict(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A card file that runs only as an ES module does not load as a script;
    registered as a module, it does."""
    path = tmp_path / "module-card.js"
    path.write_text(
        "void import.meta;\n"
        + card_source("module-card", "setConfig() {throw new Error('module');}"),
        encoding="utf-8",
    )
    config = _views({"type": "custom:module-card"})
    page_cards.refresh([path])
    [notice] = definitions.validate(config, page_cards)
    assert str(path) in notice

    page_cards.refresh([path], {path})

    assert definitions.validate(config, page_cards) == [
        "views[0].cards[0] (custom:module-card): module"
    ]


@pytest.mark.usefixtures("fresh_card_state")
def test_a_newly_used_builtin_card_type_gets_the_verdict_of_a_fresh_page(
    page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """The page loads a dashboard's built-in card types before any resource
    runs; a save that uses another one is checked as a new page checks it."""
    definitions.validate(_views({"type": "tile", "entity": "light.x"}), page_cards)
    config = _views({"type": "calendar"})

    reused = definitions.validate(config, page_cards)

    fresh_page = cc.CustomCards(real_dom())
    try:
        fresh = definitions.validate(config, fresh_page)
    finally:
        fresh_page.close()
    assert fresh
    assert reused == fresh


_LOOPS = {
    "card": "setConfig() {globalThis.runs++; while (true) {}}",
    "editor": "setConfig() {}\nstatic getConfigElement() {globalThis.runs++; while (true) {}}",
}


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize("looping", sorted(_LOOPS))
def test_a_card_type_that_did_not_answer_is_not_run_again(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
    looping: str,
) -> None:
    """A card (or its editor) that did not answer is not run for every card of
    its type: many such cards would use up the time a save has for all of
    them. The last card reports how often the loop ran."""
    monkeypatch.setattr(card_page, "CALL_SECONDS", 0.2)
    source = (
        "globalThis.runs = 0;\n"
        + card_source("loop-card", _LOOPS[looping])
        + card_source("count-card", "setConfig() {throw new Error('runs ' + runs);}")
    )
    path = tmp_path / "cards.js"
    path.write_text(source, encoding="utf-8")
    page_cards.refresh([path])
    cards = [{"type": "custom:loop-card"}] * 3 + [{"type": "custom:count-card"}]

    warnings = definitions.validate(_views(*cards), page_cards)

    assert "views[0].cards[3] (custom:count-card): runs 1" in warnings, warnings


# --- a page kept over many saves (#3568) -------------------------------------


@pytest.mark.usefixtures("fresh_card_state")
def test_cards_that_set_timers_do_not_use_up_the_page(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A queued timer kept its card in memory, so after a few saves the page was
    full and no card of any dashboard was checked until Home Assistant restarted."""
    # A tenth of the page's memory for each card the page still holds.
    held = card_page.PAGE_MEMORY // 160
    set_timer = f"const held = new Array({held}).fill(0); setTimeout(() => held);"
    page_cards.refresh([card_file(tmp_path / "card.js", "timer-card", set_timer)])
    config = _views(*({"type": "custom:timer-card", "n": n} for n in range(20)))

    assert definitions.validate(config, page_cards) == []


@pytest.mark.usefixtures("fresh_card_state")
def test_a_page_that_ran_out_of_memory_is_made_again(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    fill = (
        "globalThis.kept = globalThis.kept || [];"
        " for (let n = 1e6; n >= 1; n = n / 10)"
        " { try { for (;;) kept.push(new Array(n).fill(0)); } catch (e) {} }"
    )
    page_cards.refresh([card_file(tmp_path / "card.js", "greedy-card", fill)])
    # The same card types throughout: a new one gets a new page anyway.
    unknown = {"type": "tyle", "text": "x" * 200_000}

    first = definitions.validate(
        _views({"type": "custom:greedy-card"}, unknown), page_cards
    )

    where = "views[0].cards[1]"
    assert first[-1] == f"1 card not checked (memory budget), first at {where}"
    assert definitions.validate(_views(unknown), page_cards) == [
        "views[0].cards[0] (tyle): Unknown type encountered: tyle"
    ]


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize("first", [0, 9])
def test_a_save_ends_before_its_page_is_out_of_memory(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    first: int,
) -> None:
    """QuickJS can crash Home Assistant when memory runs out while a card
    compiles code, as button-card does for each template (#3568)."""
    # Each card keeps a twentieth of the page's memory and says when it got none.
    held = card_page.PAGE_MEMORY // 320
    keep = (
        "globalThis.kept = globalThis.kept || [];"
        f" try {{ kept.push(new Array({held}).fill(0)); }}"
        " catch (e) { globalThis.kept = null; throw new TypeError('no memory'); }"
    )
    light = card_file(tmp_path / "light.js", "light-card", "")
    page_cards.refresh([light, card_file(tmp_path / "card.js", "keeping-card", keep)])
    # Cards that take nothing, with and without ones before them that do, so the
    # rest fills up all of a sudden.
    light_card, keeping = ["custom:light-card"], ["custom:keeping-card"]
    kinds = [*keeping * first, *light_card * 60, *keeping * 30]
    config = _views(*({"type": kind, "n": n} for n, kind in enumerate(kinds)))

    [notice] = definitions.validate(config, page_cards)

    assert "cards not checked (memory budget)" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_large_cards_end_before_a_nearly_full_page_is_out_of_memory(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """After cards that took nothing, several of the largest popular ones passed
    the page's limit without a look at its memory (#3568)."""
    fill = tmp_path / "fill.js"
    fill.write_text(kept_memory(card_page.PAGE_MEMORY - 100 * 1024 * 1024), "utf-8")
    twelve = "Array.from({ length: 9 }, () => new Array(65536).fill(0))"
    keep = (
        "globalThis.more = globalThis.more || [];"
        f" try {{ more.push({twelve}); }}"
        " catch (e) { globalThis.more = null; throw new TypeError('no memory'); }"
    )
    light = card_file(tmp_path / "light.js", "light-card", "")
    page_cards.refresh([fill, light, card_file(tmp_path / "k.js", "big-card", keep)])
    kinds = [*["custom:light-card"] * 30, *["custom:big-card"] * 8]
    config = _views(*({"type": kind, "n": n} for n, kind in enumerate(kinds)))

    [notice] = definitions.validate(config, page_cards)

    assert "cards not checked (memory budget)" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_a_stack_the_page_has_no_room_for_is_not_created(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A stack makes all its cards in one call: they ran out of memory there,
    where QuickJS can crash Home Assistant, and the save said nothing."""
    # The three cards of 12 MB fit once, not a second time.
    fill = tmp_path / "fill.js"
    fill.write_text(kept_memory(card_page.PAGE_MEMORY - 118 * 1024 * 1024), "utf-8")
    twelve = "Array.from({ length: 9 }, () => new Array(65536).fill(0))"
    keep = (
        "globalThis.more = globalThis.more || [];"
        f" try {{ more.push({twelve}); }} catch (e) {{ globalThis.more = null; throw e; }}"
    )
    page_cards.refresh([fill, card_file(tmp_path / "k.js", "big-card", keep)])
    big, tile = {"type": "custom:big-card"}, {"type": "markdown", "content": "a"}
    stack = {"type": "vertical-stack", "cards": [big] * 3}

    [notice] = definitions.validate(
        _views({"type": "vertical-stack", "cards": [tile] * 9}, stack), page_cards
    )

    assert notice == "1 card not checked (memory budget), first at views[0].cards[1]"


@pytest.mark.usefixtures("fresh_card_state")
def test_a_custom_card_may_define_the_cards_that_stand_in_it(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """Checked before it, such a card was called missing."""
    inner = "class extends HTMLElement { setConfig() {} }"
    define = f"customElements.define('inner-card', {inner});"
    page_cards.refresh([card_file(tmp_path / "outer.js", "outer-card", define)])
    card = {"type": "custom:outer-card", "cards": [{"type": "custom:inner-card"}]}

    assert definitions.validate(_views(card), page_cards) == []


@pytest.mark.usefixtures("fresh_card_state")
def test_a_card_file_is_loaded_only_into_a_page_with_room_for_it(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """QuickJS can crash Home Assistant when memory runs out while it compiles a
    card file (#3568). The save names the file."""
    greedy = tmp_path / "greedy.js"
    # Leaves some 20 MB beside the frontend's own modules, half of what the next
    # file needs.
    fill = kept_memory(card_page.PAGE_MEMORY - 80 * 1024 * 1024)
    greedy.write_text(fill, encoding="utf-8")
    large = card_file(tmp_path / "large.js", "last-card", "")
    with large.open("a", encoding="utf-8") as stream:
        stream.write("//" + "x" * 7_000_000)

    page_cards.refresh([greedy, large])
    [notice] = definitions.validate(_views({"type": "custom:last-card"}), page_cards)

    assert f"{large} (the dashboard page is full)" in notice


@pytest.mark.usefixtures("fresh_card_state")
def test_large_files_that_take_little_memory_keep_no_other_file_out(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A card went unchecked on a page with most of its memory left."""
    padded = [tmp_path / f"padded{n}.js" for n in range(4)]
    for path in padded:
        path.write_text("//" + "x" * 7_000_000, encoding="utf-8")
    card = card_file(tmp_path / "card.js", "last-card", "")

    page_cards.refresh([*padded, card])

    assert definitions.validate(_views({"type": "custom:last-card"}), page_cards) == []


def test_a_card_file_too_large_for_its_sandbox_is_not_compiled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sandbox that describes a card has little memory: compiling a large
    file there could run out of it and crash Home Assistant (#3568)."""
    monkeypatch.setattr(cc, "BUNDLE_MEMORY", 24 * 1024 * 1024)
    large = card_file(tmp_path / "large.js", "large-card", "")
    with large.open("a", encoding="utf-8") as stream:
        stream.write("//" + "x" * (cc.MAX_SOURCE_BYTES - 10_000))
    with counted_context_calls(monkeypatch, "module") as compiled:
        custom = cc.CustomCards(real_dom())
        try:
            custom.refresh([large], {large})
            [resource] = custom.status()["resources"]
        finally:
            custom.close()

    assert resource == {"resource": str(large), "reason": "memory limit"}
    assert compiled == []


def test_a_card_that_fills_its_sandbox_while_loading_is_not_kept(
    tmp_path: Path, page_cards: cc.CustomCards
) -> None:
    """Its form would be read with next to no memory left, where compiling a
    line of code can crash Home Assistant (#3568)."""
    path = card_file(tmp_path / "card.js", "filling-card", "")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(kept_memory(cc.BUNDLE_MEMORY + 2 * 1024 * 1024))

    page_cards.refresh([path])

    [resource] = page_cards.status()["resources"]
    assert resource == {"resource": str(path), "reason": "memory limit"}


def test_a_sandbox_its_editors_filled_is_made_again(
    tmp_path: Path, page_cards: cc.CustomCards
) -> None:
    """advanced-camera-card filled its sandbox after a number of descriptions,
    where the next one could crash Home Assistant (#3568)."""
    # Each description keeps a fifth of the sandbox's share.
    held = cc.BUNDLE_MEMORY // 16 // 5
    form = (
        "static getConfigForm() { globalThis.kept = globalThis.kept || [];"
        f" kept.push(new Array({held}).fill(0));"
        " return { schema: [{ name: 'kept', selector: {} }] }; }"
    )
    path = tmp_path / "card.js"
    tags = [f"hoarding-card-{n}" for n in range(12)]
    path.write_text("".join(card_source(tag, form) for tag in tags), "utf-8")

    for tag in tags:
        page_cards.refresh([path])
        described = page_cards.describe(tag)
        assert described is not None and described["fields"] is not None


@pytest.mark.usefixtures("fresh_card_state")
def test_nothing_but_the_card_files_is_compiled_beside_them(
    tmp_path: Path, definitions: cd.CardDefinitions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading whether each card file had loaded compiled a line of code after
    the cards had filled the page, which crashed Home Assistant (#3568)."""
    path = card_file(tmp_path / "card.js", "module-card", "")
    config = _views({"type": "custom:module-card"})
    with counted_context_calls(monkeypatch, "eval", "module") as compiled:
        custom = cc.CustomCards(real_dom())
        try:
            custom.refresh([path], {path})
            assert definitions.validate(config, custom) == []
            # The component's own source, then the card file: in the card's
            # sandbox and on the dashboard page.
            assert compiled == ["eval", "module"] * 2
            compiled.clear()

            assert definitions.validate(config, custom) == []

            assert compiled == []
        finally:
            custom.close()
