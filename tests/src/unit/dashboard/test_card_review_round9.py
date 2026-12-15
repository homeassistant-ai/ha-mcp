"""What a save says when cards, their editors or their resources need more than
the dashboard page gives them (#3407).

Cards run on the installed frontend's own card creation and card editor over
the bundled linkedom, as in ``test_card_page_coverage``.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import card_page

from .._card_definitions_core import card_source, cc, cd
from .._card_definitions_core import custom_cards as custom_cards
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import page_cards as page_cards

pytestmark = pytest.mark.usefixtures("fresh_card_state")

_UNANSWERED_EDITOR = (
    "the card's visual editor was not checked: it did not answer in the dashboard page"
)


def _views(*cards: dict[str, Any]) -> dict[str, Any]:
    return {"views": [{"cards": list(cards)}]}


def _resource(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


def _with_editor(tag: str, editor: str) -> str:
    """Card ``tag`` whose visual editor is an element with class body ``editor``."""
    return card_source(f"{tag}-editor", editor) + card_source(
        tag,
        "setConfig(c) {}",
        f"static getConfigElement() {{ return document.createElement('{tag}-editor'); }}",
    )


def test_resources_share_one_loading_time(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each looping resource would otherwise hold the page for a full call limit,
    and the saves waiting for it with it. Once their time is spent, the rest do
    not run, and the save names them."""
    monkeypatch.setattr(card_page, "RESOURCES_SECONDS", 0.5)
    loops = [_resource(tmp_path, f"loop{i}.js", "while (true) {}\n") for i in range(3)]
    page_cards.refresh(loops)

    warnings = definitions.validate(
        _views({"type": "custom:any-card"}, {"type": "entity"}), page_cards
    )

    [notice] = [w for w in warnings if "did not load on the dashboard page" in w]
    for path in loops[1:]:
        assert f"{path} (the dashboard page ran out of time to load it)" in notice
    # The page still checks cards.
    assert "views[0].cards[1] (entity): Entity must be specified" in warnings


def test_a_module_that_fails_before_defining_its_card_did_not_load(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """The card is not missing: the resource that defines it failed."""
    path = _resource(
        tmp_path,
        "failing.js",
        "throw new Error('module failed');\n" + card_source("failing-card"),
    )
    page_cards.refresh([path], {path})

    warnings = definitions.validate(_views({"type": "custom:failing-card"}), page_cards)

    assert warnings == [
        (
            "1 custom card not checked (first at views[0].cards[0]): these resources "
            "did not load on the dashboard page and may define it: "
            f"{path} (resource could not run in the dashboard page)"
        )
    ]


def test_describe_names_a_module_that_failed_before_defining_its_card(
    tmp_path: Path, custom_cards: cc.CustomCards
) -> None:
    path = _resource(
        tmp_path,
        "failing.js",
        "throw new Error('module failed');\n" + card_source("failing-card"),
    )
    custom_cards.refresh([path], {path})

    assert custom_cards.describe("failing-card") is None
    assert [r["resource"] for r in custom_cards.status()["resources"]] == [str(path)]


def test_an_editor_needing_a_missing_browser_api_is_no_verdict(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """The frontend's editor shows what the editor threw; when that is a browser
    API the page lacks, the config is not what it rejects."""
    path = _resource(
        tmp_path,
        "api.js",
        _with_editor("api-card", "setConfig(c) { new BroadcastChannel('x'); }"),
    )
    page_cards.refresh([path])

    warnings = definitions.validate(_views({"type": "custom:api-card"}), page_cards)

    assert warnings == [
        (
            "views[0].cards[0] (custom:api-card): configuration check inconclusive "
            "(ReferenceError: BroadcastChannel is not defined); this may reflect an "
            "unavailable browser API, so it does not establish invalid configuration"
        )
    ]


def test_an_editor_gets_the_dashboard_as_the_edit_dialog_passes_it(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """The frontend hands the dashboard's config to an editor that declares a
    ``lovelace`` property (button-card's reads its templates there)."""
    path = _resource(
        tmp_path,
        "lovelace.js",
        _with_editor(
            "lovelace-card",
            "lovelace = undefined;\n"
            "setConfig(c) { if (this.lovelace.views.length !== 1) throw new Error('views'); }",
        ),
    )
    page_cards.refresh([path])

    assert (
        definitions.validate(_views({"type": "custom:lovelace-card"}), page_cards) == []
    )


def test_an_editor_that_failed_to_load_is_named_with_the_frontends_text(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """The frontend's editor shows why it could not build the card's editor;
    that is about the editor, not the config."""
    path = _resource(
        tmp_path,
        "rejected.js",
        card_source(
            "rejected-card",
            "setConfig(c) {}",
            "static getConfigElement() { return Promise.reject(new Error('no editor here')); }",
        ),
    )
    page_cards.refresh([path])

    warnings = definitions.validate(
        _views({"type": "custom:rejected-card"}), page_cards
    )

    assert warnings == [
        (
            "views[0].cards[0] (custom:rejected-card): the card's visual editor was "
            "not checked: it did not load (no editor here)"
        )
    ]


def test_an_editor_still_loading_is_reported_unchecked(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    path = _resource(
        tmp_path,
        "pending.js",
        card_source(
            "pending-card",
            "setConfig(c) {}",
            "static getConfigElement() { return new Promise(function () {}); }",
        ),
    )
    page_cards.refresh([path])

    warnings = definitions.validate(_views({"type": "custom:pending-card"}), page_cards)

    assert warnings == [
        f"views[0].cards[0] (custom:pending-card): {_UNANSWERED_EDITOR}"
    ]


def test_an_unanswered_editor_is_named_past_the_diagnostic_cap(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(card_page, "EDITOR_SECONDS", 0.2)
    path = _resource(
        tmp_path,
        "hung.js",
        _with_editor("hung-card", "setConfig(c) { while (true) {} }"),
    )
    page_cards.refresh([path])
    # More findings than a save lists before the editor's card.
    cards = [{"type": "entity"}] * 25 + [{"type": "custom:hung-card"}]

    warnings = definitions.validate(_views(*cards), page_cards)

    assert any(w.startswith("...and ") for w in warnings), warnings
    where = "views[0].cards[25] (custom:hung-card)"
    assert f"{where}: {_UNANSWERED_EDITOR}" in warnings, warnings


@pytest.mark.parametrize(
    ("looping", "answered"),
    [
        ("card", "views[0].cards[0] (custom:toggle-card): fixed"),
        ("editor", None),
    ],
)
def test_a_corrected_config_is_checked_again(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
    looping: str,
    answered: str | None,
) -> None:
    """A config its card (or editor) did not answer for is not run again; the
    same card with another config is."""
    monkeypatch.setattr(card_page, "CALL_SECONDS", 0.2)
    monkeypatch.setattr(card_page, "EDITOR_SECONDS", 0.2)
    loop = "if (c.loop) { while (true) {} }"
    if looping == "card":
        source = card_source(
            "toggle-card", f"setConfig(c) {{ {loop} throw new Error('fixed'); }}"
        )
    else:
        source = _with_editor("toggle-card", f"setConfig(c) {{ {loop} }}")
    path = _resource(tmp_path, "toggle.js", source)
    page_cards.refresh([path])

    hung = definitions.validate(
        _views({"type": "custom:toggle-card", "loop": True}), page_cards
    )
    corrected = definitions.validate(_views({"type": "custom:toggle-card"}), page_cards)

    assert hung, hung
    assert corrected == ([answered] if answered else []), corrected


def test_a_card_that_uses_the_browsers_url_is_checked(
    page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """The frontend's iframe card parses its URL with the browser's ``URL``,
    which QuickJS lacks; the bundled core-js provides it."""
    config = _views({"type": "iframe", "url": "https://example.com"})

    assert definitions.validate(config, page_cards) == []


def test_a_hung_editor_is_asked_again_once_the_dashboards_settings_change(
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An editor that reads the dashboard's settings (button-card's templates)
    and hung on them is asked again once they are fixed."""
    monkeypatch.setattr(card_page, "EDITOR_SECONDS", 0.2)
    path = _resource(
        tmp_path,
        "settings.js",
        _with_editor(
            "settings-card",
            "lovelace = undefined;\n"
            "setConfig(c) { if (this.lovelace.loop) { while (true) {} } }",
        ),
    )
    page_cards.refresh([path])
    card = {"type": "custom:settings-card"}

    hung = definitions.validate(
        {"loop": True, "views": [{"cards": [card]}]}, page_cards
    )
    fixed = definitions.validate(
        {"loop": False, "views": [{"cards": [card]}]}, page_cards
    )

    assert hung == [f"views[0].cards[0] (custom:settings-card): {_UNANSWERED_EDITOR}"]
    assert fixed == []


def _not_loaded(where: str, path: Path, reason: str) -> str:
    return (
        f"1 custom card not checked (first at {where}): these resources did not "
        f"load on the dashboard page and may define it: {path} ({reason})"
    )


def test_a_module_that_never_finishes_loading_is_named(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    path = _resource(
        tmp_path,
        "waiting.js",
        "await new Promise(function () {});\n" + card_source("waiting-card"),
    )
    page_cards.refresh([path], {path})

    warnings = definitions.validate(_views({"type": "custom:waiting-card"}), page_cards)

    assert warnings == [
        _not_loaded(
            "views[0].cards[0]",
            path,
            "resource did not finish loading in the dashboard page",
        )
    ]


def test_a_late_rejection_is_its_own_modules(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A module that fails once a later one defines what it waits for is the
    one named; the later module loaded."""
    first = _resource(
        tmp_path,
        "first.js",
        "await customElements.whenDefined('x-ready');\nthrow new Error('first');\n",
    )
    second = _resource(
        tmp_path,
        "second.js",
        "customElements.define('x-ready', class extends HTMLElement {});\n"
        + card_source("second-card", "setConfig(c) {}"),
    )
    page_cards.refresh([first, second], {first, second})

    warnings = definitions.validate(
        _views({"type": "custom:second-card"}, {"type": "custom:other-card"}),
        page_cards,
    )

    assert warnings == [
        _not_loaded(
            "views[0].cards[1]", first, "resource could not run in the dashboard page"
        )
    ]


def test_a_save_that_stopped_waiting_builds_no_page(
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A save whose turn at the page comes after it stopped waiting leaves the
    page to the saves still waiting."""
    built: list[object] = []
    page = card_page.CardPage

    def counted(*args: Any, **kwargs: Any) -> card_page.CardPage:
        built.append(args)
        return page(*args, **kwargs)

    monkeypatch.setattr(card_page, "CardPage", counted)

    definitions.validate(
        _views({"type": "entity"}), page_cards, clock=lambda: 10.0, deadline=5.0
    )

    assert built == []


def test_a_module_that_finishes_after_a_card_ran_is_loaded(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A module that waits for what its card's ``setConfig`` does finishes
    during the save; an unknown card is then called missing again."""
    path = _resource(
        tmp_path,
        "late.js",
        "var release; var ready = new Promise(function (r) { release = r; });\n"
        + card_source("late-card", "setConfig(c) { release(); }")
        + "await ready;\n",
    )
    page_cards.refresh([path], {path})
    config = _views({"type": "custom:late-card"}, {"type": "custom:unknown-card"})

    definitions.validate(config, page_cards)
    warnings = definitions.validate(config, page_cards)

    assert warnings == [
        (
            "views[0].cards[1] (custom:unknown-card): "
            "Custom element doesn't exist: unknown-card."
        )
    ]


def test_a_card_defined_once_another_card_ran_is_not_called_missing(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A module defines a second card only once its first card's ``setConfig``
    ran; the frontend creates the second card again once it is defined, so a
    save that checked it earlier does not call it missing."""
    path = _resource(
        tmp_path,
        "chain.js",
        "var release; var ready = new Promise(function (r) { release = r; });\n"
        + card_source("first-card", "setConfig(c) { release(); }")
        + "await ready;\n"
        + card_source("second-card", "setConfig(c) {}"),
    )
    page_cards.refresh([path], {path})

    warnings = definitions.validate(
        _views({"type": "custom:second-card"}, {"type": "custom:first-card"}),
        page_cards,
    )

    assert warnings == []


def test_a_chain_of_modules_that_finish_during_the_save_is_followed(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A card checked again lets another module finish: that one is not named,
    and a card no module defines is called missing."""
    first = _resource(
        tmp_path,
        "first.js",
        "var release; var ready = new Promise(function (r) { release = r; });\n"
        + card_source("trigger-card", "setConfig(c) { release(); }")
        + "await ready;\n"
        + card_source("bridge-card", "setConfig(c) { globalThis.bridged(); }"),
    )
    second = _resource(
        tmp_path,
        "second.js",
        "await new Promise(function (r) { globalThis.bridged = r; });\n",
    )
    page_cards.refresh([first, second], {first, second})

    warnings = definitions.validate(
        _views(
            {"type": "custom:bridge-card"},
            {"type": "custom:trigger-card"},
            {"type": "custom:unknown-card"},
        ),
        page_cards,
    )

    assert warnings == [
        (
            "views[0].cards[2] (custom:unknown-card): "
            "Custom element doesn't exist: unknown-card."
        )
    ]


async def _saved(
    hass: HomeAssistant,
    definitions: cd.CardDefinitions,
    page_cards: cc.CustomCards,
    config: dict[str, Any],
    states: dict[str, Any],
) -> list[str]:
    """The warnings of a save of ``config`` while Core's states are ``states``."""
    check = partial(definitions.validate, config, page_cards, states=states)
    warnings: list[str] = await hass.async_add_executor_job(check)
    return warnings


def _light(hass: HomeAssistant, config: dict[str, Any], state: str) -> dict[str, Any]:
    """Core's states for ``config`` once its light is ``state``."""
    hass.states.async_set("light.bed", state)
    return cd.config_states(hass, config)


async def test_a_hung_editor_is_asked_again_once_a_state_changes(
    hass: HomeAssistant,
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An editor reads Home Assistant's states: one that hung on an entity's
    state is asked again once that state is another."""
    monkeypatch.setattr(card_page, "EDITOR_SECONDS", 0.2)
    path = _resource(
        tmp_path,
        "state.js",
        _with_editor(
            "state-card",
            "setConfig(c) { while (this.hass.states[c.entity].state === 'on') {} }",
        ),
    )
    page_cards.refresh([path])
    config = _views({"type": "custom:state-card", "entity": "light.bed"})

    lit = _light(hass, config, "on")
    hung = await _saved(hass, definitions, page_cards, config, lit)
    again = await _saved(hass, definitions, page_cards, config, lit)
    dark = _light(hass, config, "off")
    off = await _saved(hass, definitions, page_cards, config, dark)

    assert hung == [f"views[0].cards[0] (custom:state-card): {_UNANSWERED_EDITOR}"]
    assert again == hung
    assert off == []


async def test_only_the_last_states_a_hung_editor_was_asked_on_are_kept(
    hass: HomeAssistant,
    tmp_path: Path,
    page_cards: cc.CustomCards,
    definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An editor that never answers is asked once for each change of the
    states, and the page keeps one set of states for it, not every set it was
    ever asked on: going back to earlier states asks it again."""
    monkeypatch.setattr(card_page, "EDITOR_SECONDS", 0.2)
    path = _resource(
        tmp_path,
        "counted.js",
        "globalThis.asked = 0;\n"
        + _with_editor("hung-card", "setConfig(c) { asked++; while (true) {} }")
        + card_source(
            "count-card", "setConfig(c) { throw new Error('asked ' + asked); }"
        ),
    )
    page_cards.refresh([path])
    config = _views(
        {"type": "custom:hung-card", "entity": "light.bed"},
        {"type": "custom:count-card"},
    )
    lit, dark = _light(hass, config, "on"), _light(hass, config, "off")

    counts = [
        (await _saved(hass, definitions, page_cards, config, states))[0]
        for states in (lit, lit, dark, lit)
    ]

    assert counts == [
        f"views[0].cards[1] (custom:count-card): asked {times}"
        for times in (1, 1, 2, 3)
    ]
