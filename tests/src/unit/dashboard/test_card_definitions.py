"""Card definitions read from Home Assistant's frontend (#2632).

The component builds an index from the frontend Core serves (the installed
``home-assistant-frontend``), checks a saved dashboard against it, and answers
``dashboard_cards`` with a card's editor form. These run the index on that real
frontend, the command and the describe tool on a real ``hass``, and custom
cards through their real QuickJS sandbox.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar

from custom_components.ha_mcp_tools.page_host import HostedPage
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.visibility import resolver
from ha_mcp.visibility.model import VisibilityConfig
from ha_mcp.visibility.persistence import save_visibility_config

from .._card_definitions_core import (
    CardIndex,
    InstallCustomCard,
    assert_described_without_a_form,
    card_description,
    card_file,
    card_name,
    cc,
    cd,
    counted_context_calls,
    dcw,
    describe_mod,
    frontend_strings,
    not_in_the_editor,
    real_definitions,
)
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import custom_cards as custom_cards
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import installed_custom_card as installed_custom_card
from .._card_definitions_core import page_cards as page_cards
from .._card_definitions_core import stalled_card_refresh as stalled_card_refresh

__all__ = ["cc", "cd", "dcw", "describe_mod"]

_PER_CARD = 16 * 1024 * 1024  # one sandbox's heap allowance in these tests
# A card type no frontend registers.
_NO_SUCH_CARD = "no-such-card"
# Built-in cards whose editor shows no form: it edits conditions and child cards.
_CARDS_WITHOUT_A_FORM = ("conditional", "entity-filter")
_GENERIC = "ui.panel.lovelace.editor.card.generic."


@pytest.fixture
async def picker_states(hass: HomeAssistant) -> dict[str, Any]:
    """What the card picker makes new cards from, as the frontend's
    ``hass.states`` holds Core's states."""
    hass.states.async_set("light.bed", "on")
    hass.states.async_set("sensor.temperature", "21", {"unit_of_measurement": "°C"})
    hass.states.async_set("weather.home", "sunny")
    return cd.frontend_states(hass.states.async_all())


def _paths(warnings: list[str]) -> list[str]:
    return [warning.split(":")[0].split(" (")[0] for warning in warnings]


def _views(*cards: dict[str, Any]) -> dict[str, Any]:
    return {"views": [{"cards": list(cards)}]}


def _option_names(fields: list[dict[str, Any]]) -> list[str]:
    """The config keys a described form stores: an unnamed or flattened group's
    fields sit beside its siblings, a named group nests under its own key."""
    names: list[str] = []
    for field in fields:
        children = field.get("schema")
        if isinstance(children, list) and (
            not field.get("name") or field.get("flatten")
        ):
            names.extend(_option_names(children))
        elif field.get("name"):
            names.append(field["name"])
    return names


# --- the index on the real frontend -------------------------------------------


def test_every_card_position_is_checked_except_an_entity_filters_card(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    """A card in a stack, a section or a conditional is checked; an
    entity-filter's ``card`` is not (its parent fills it in)."""
    config = {
        "views": [
            {
                "cards": [
                    {"type": _NO_SUCH_CARD},
                    {"type": "vertical-stack", "cards": [{"type": _NO_SUCH_CARD}]},
                    {
                        "type": "conditional",
                        "conditions": [],
                        "card": {"type": _NO_SUCH_CARD},
                    },
                    {
                        "type": "entity-filter",
                        "entities": ["light.x"],
                        "state_filter": ["on"],
                        "card": {"title": "rows"},
                    },
                ],
                "sections": [{"cards": [{"type": _NO_SUCH_CARD}]}, "not a section"],
            },
            {"strategy": {"type": "original-states"}},
        ]
    }

    assert _paths(definitions.validate(config, page_cards)) == [
        "views[0].cards[0]",
        "views[0].cards[1].cards[0]",
        "views[0].cards[2].card",
        "views[0].sections[0].cards[0]",
    ]


def test_a_card_without_a_type_or_with_a_misspelt_one_is_flagged(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    """The frontend's own error card names each problem."""
    cards: list[dict[str, Any]] = [
        {"entity": "light.x"},
        {"type": "tyle"},
        {"type": "custom:x-card"},
        {"type": "tile", "entity": "light.x"},
    ]

    warnings = definitions.validate(_views(*cards), page_cards)

    assert warnings == [
        "views[0].cards[0]: No card type configured",
        "views[0].cards[1] (tyle): Unknown type encountered: tyle",
        "views[0].cards[2] (custom:x-card): Custom element doesn't exist: x-card.",
    ]


def test_header_and_a_custom_cards_children_are_checked_but_not_its_metadata(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    config = {
        "views": [
            {
                "header": {"card": {"type": _NO_SUCH_CARD}},
                "cards": [
                    {
                        "type": "custom:button-card",
                        "custom_fields": {
                            "label": "plain text",
                            "nested": {
                                "card": {
                                    "type": "custom:state-switch",
                                    "states": {
                                        "on": {
                                            "type": "tyle",
                                            "features": [{"type": "light-brightness"}],
                                        },
                                    },
                                }
                            },
                        },
                    }
                ],
            }
        ]
    }

    assert definitions.validate(config, page_cards) == [
        (
            f"views[0].header.card ({_NO_SUCH_CARD}): "
            f"Unknown type encountered: {_NO_SUCH_CARD}"
        ),
        (
            "views[0].cards[0] (custom:button-card): "
            "Custom element doesn't exist: button-card."
        ),
        (
            'views[0].cards[0].custom_fields["nested"].card (custom:state-switch): '
            "Custom element doesn't exist: state-switch."
        ),
        (
            'views[0].cards[0].custom_fields["nested"].card.states["on"] (tyle): '
            "Unknown type: tyle"
        ),
    ]


def test_warnings_are_capped_and_say_how_many_were_left_out(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    few = definitions.validate(_views({"type": "a"}, {"type": "b"}), page_cards)
    many = definitions.validate(
        _views(*({"type": f"t{i}"} for i in range(25))), page_cards
    )

    assert len(few) == 2
    left_out = 25 - (len(many) - 1)
    assert 0 < left_out < 25
    assert many[-1] == f"...and {left_out} more card diagnostics"


def test_an_option_the_editor_does_not_take_is_reported_as_the_frontend_does(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    """The card's visual editor answers each config; with no card-mod installed
    it does not take ``card_mod`` either."""
    cards: list[dict[str, Any]] = [
        {"type": "tile", "entity": "light.x", "colour": "red"},
        {"type": "tile", "entity": "light.x", "card_mod": {"style": "x"}},
        {"type": "tile", "entity": "light.x", "tap_action": {"action": "bad"}},
        {"type": "tile", "entity": "light.x"},
    ]

    warnings = definitions.validate(_views(*cards), page_cards)

    assert warnings[:2] == [
        f"views[0].cards[0] (tile): {not_in_the_editor('colour')}",
        f"views[0].cards[1] (tile): {not_in_the_editor('card_mod')}",
    ]
    [action] = warnings[2:]
    assert action.startswith("views[0].cards[2] (tile): ")
    assert "'tap_action.action'" in action and '"bad"' in action


def test_card_types_carry_the_names_the_frontend_translates(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    listed = {card["type"]: card for card in definitions.card_types()}

    for card_type in ("tile", "entities"):
        assert listed[card_type]["name"] == card_name(card_type)
        assert listed[card_type]["description"] == card_description(card_type)
    # A card the frontend registers but never names is known, not listed.
    assert "shopping-list" not in listed
    shopping_list = {"type": "shopping-list", "entity": "todo.shopping_list"}
    assert definitions.validate(_views(shopping_list), page_cards) == []


def test_the_index_keeps_inherited_cards_but_excludes_dialogs(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    """A card with no translated name is a card when it implements, or inherits,
    ``setConfig`` (``shopping-list``); a dialog registered under a ``hui-*-card``
    tag is not one."""
    cards: list[dict[str, Any]] = [
        {"type": "horizontal-stack", "cards": []},
        {"type": "dialog-edit"},
        {"type": "shopping-list", "entity": "todo.shopping_list"},
    ]

    assert definitions.validate(_views(*cards), page_cards) == [
        "views[0].cards[1] (dialog-edit): Unknown type encountered: dialog-edit"
    ]


def _has_form_field(fields: list[Any]) -> bool:
    return any(
        "selector" in field or _has_form_field(field.get("schema") or [])
        for field in fields
        if isinstance(field, dict)
    )


def test_every_card_editor_form_is_read(
    definitions: cd.CardDefinitions, picker_states: dict[str, Any]
) -> None:
    """Every card the picker lists is described by the fields its own editor
    shows for a new card, and by the keys that editor takes. Frontend builds
    move forms between bundling shapes, and each move dropped whole card
    families at once (#3212)."""
    described = {
        card["type"]: definitions.describe(card["type"], picker_states) or {}
        for card in definitions.card_types()
    }

    unread = {t for t, d in described.items() if not _has_form_field(d["fields"] or [])}
    assert unread == set(_CARDS_WITHOUT_A_FORM)
    assert not {t: d["warnings"] for t, d in described.items() if "warnings" in d}
    # The entity filter's editor is neither an element nor a form of the card's.
    assert {t for t, d in described.items() if "options" not in d} == {"entity-filter"}


@pytest.mark.parametrize("card_type", _CARDS_WITHOUT_A_FORM)
def test_a_card_without_an_editor_form_lists_no_fields_and_claims_no_coverage(
    definitions: cd.CardDefinitions, card_type: str
) -> None:
    assert_described_without_a_form(definitions.describe(card_type))


def test_new_cards_do_not_add_up_in_the_editors_memory(
    definitions: cd.CardDefinitions,
) -> None:
    """The picker and editor page is kept for the process, and every card
    described makes a new editor on it. The page's engine frees what is left
    every few dozen cards, so the lowest level of one stretch is compared with
    that of the next."""

    def grown(page: Any) -> int:
        used = []
        for _ in range(120):
            page.new_card("tile", {}, {})
            used.append(page.memory)
        return int(min(used[75:]) - min(used[30:75]))

    assert definitions.editors(grown) < 8 * 1024 * 1024


def test_an_editor_without_its_form_is_described_by_what_it_says_instead(
    definitions: cd.CardDefinitions,
) -> None:
    """The weather card's editor of some frontends shows no form for a card
    with no entity, and says why, once."""
    described = definitions.describe("weather-forecast")

    assert described is not None
    assert described["new_card"] == {"type": "weather-forecast", "entity": ""}
    if described["fields"]:
        assert "warnings" not in described
    else:
        [warning] = described["warnings"]
        assert "attributes" in warning


def test_every_option_listed_is_accepted_and_an_unlisted_one_is_flagged(
    definitions: cd.CardDefinitions,
    page_cards: cc.CustomCards,
    picker_states: dict[str, Any],
) -> None:
    """A description that listed an option the card's editor does not take would
    have the caller write a config that editor rejects. A form's own field is
    not always one: the alert card's form has fields its editor stores under
    other keys."""
    described = {
        card["type"]: definitions.describe(card["type"], picker_states) or {}
        for card in definitions.card_types()
    }
    options = {
        card_type: dict.fromkeys(d["options"])
        for card_type, d in described.items()
        if "options" in d
    }
    # One page loads every card type; each check below reuses it.
    definitions.validate(_views(*({"type": t} for t in options)), page_cards)

    for card_type, names in options.items():
        listed = definitions.validate(_views({**names, "type": card_type}), page_cards)
        assert not [
            w for w in listed if any(not_in_the_editor(n) in w for n in names)
        ], card_type
    for card_type in ("tile", "entity", "area", "map"):
        unlisted = definitions.validate(
            _views({"type": card_type, "unlisted": 1}), page_cards
        )
        assert (
            f"views[0].cards[0] ({card_type}): {not_in_the_editor('unlisted')}"
            in unlisted
        ), card_type


def test_a_new_card_is_the_card_pickers_and_its_options_the_editors(
    definitions: cd.CardDefinitions,
    picker_states: dict[str, Any],
) -> None:
    described = definitions.describe("tile", picker_states)

    assert described is not None
    assert described["new_card"] == {"type": "tile", "entity": "light.bed"}
    # Options the editor takes outside its forms are listed too.
    assert {"entity", "vertical", "features"} <= set(described["options"])
    entity = next(f for f in described["fields"] if f["name"] == "entity")
    assert entity["label"] == frontend_strings()[f"{_GENERIC}entity"]


def test_a_group_the_form_nests_keeps_its_fields(
    definitions: cd.CardDefinitions,
    picker_states: dict[str, Any],
) -> None:
    described = definitions.describe("gauge", picker_states)

    assert described is not None
    groups = [f for f in described["fields"] if isinstance(f.get("schema"), list)]
    assert groups
    assert all(_has_form_field(group["schema"]) for group in groups)


def test_a_form_that_needs_selected_options_still_describes(
    definitions: cd.CardDefinitions,
) -> None:
    """The alarm panel's form reads which states are available; with none
    selected it still lists its states."""
    described = definitions.describe("alarm-panel")

    assert described is not None
    states = next(f for f in described["fields"] if f["name"] == "states")
    assert states["selector"]["select"]["options"]


# --- the index on a real hass ------------------------------------------------


async def test_card_warnings_never_fail_a_write(
    hass: HomeAssistant, card_index: CardIndex
) -> None:
    """The check is advice: a dashboard it cannot check still saves."""
    unreadable = {"views": [{"cards": [{"type": "tile", "entity": object()}]}]}
    flagged = {
        "views": [{"cards": [{"type": "tile", "entity": "light.x", "colour": "red"}]}]
    }

    [unchecked] = await cd.async_card_warnings(hass, unreadable)
    assert "not checked" in unchecked
    assert len(await cd.async_card_warnings(hass, flagged)) == 1


async def test_first_use_shares_one_background_index_build(
    hass: HomeAssistant, card_index: CardIndex
) -> None:
    card_index.frontend.hold()
    assert await cd.async_get_definitions(hass, timeout=0.01) is None
    assert await cd.async_get_definitions(hass, timeout=0.01) is None

    card_index.frontend.release()
    definitions = await cd.async_get_definitions(hass, timeout=10)

    assert definitions is not None
    assert await cd.async_get_definitions(hass) is definitions
    assert card_index.frontend.calls == 1
    card_index.runtime.assert_awaited_once()


async def test_a_stuck_index_build_cannot_hold_a_saved_write(
    hass: HomeAssistant, card_index: CardIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save whose check outlasts its budget says the cards were not checked
    and that a retry may check them, rather than saying nothing."""
    config = _views({"type": "tyle"})
    card_index.frontend.hold()
    with monkeypatch.context() as short_budget:
        short_budget.setattr(cd, "CARD_WORK_SECONDS", 0.05)

        [notice] = await asyncio.wait_for(cd.async_card_warnings(hass, config), 2)

    assert "not checked" in notice and "try the save again" in notice
    card_index.frontend.release()
    assert await cd.async_get_definitions(hass, timeout=10) is not None
    assert await cd.async_card_warnings(hass, config) == [
        "views[0].cards[0] (tyle): Unknown type encountered: tyle"
    ]


# --- server: ha_config_get_dashboard(describe=True) ---------------------------


async def test_describe_returns_the_editor_form_as_the_frontend_defines_it(
    card_index: CardIndex,
    definitions: cd.CardDefinitions,
    component_core_client: HomeAssistantClient,
) -> None:
    """A reshaped form drops what ha-form reads: selectors, groups, ``flatten``."""
    result = await describe_mod.describe_card_response(component_core_client, "tile")

    described = definitions.describe("tile")
    assert described is not None
    assert result == {"success": True, **described}


async def test_describe_makes_the_new_card_from_what_the_instance_has(
    hass: HomeAssistant,
    card_index: CardIndex,
    area_registry: ar.AreaRegistry,
    component_core_client: HomeAssistantClient,
) -> None:
    """The card picker fills a new card from the entities, the areas and its own
    texts: a description made without them is not the picker's."""
    hass.states.async_set("light.bed", "on")
    kitchen = area_registry.async_create("Kitchen")

    described = {
        card_type: await describe_mod.describe_card_response(
            component_core_client, card_type
        )
        for card_type in ("tile", "area", "heading")
    }

    assert described["tile"]["new_card"] == {"type": "tile", "entity": "light.bed"}
    assert described["area"]["new_card"]["area"] == kitchen.id
    assert described["heading"]["new_card"]["heading"]
    assert not [d["warnings"] for d in described.values() if "warnings" in d]


async def test_describe_makes_the_new_card_without_an_entity_the_server_hides(
    hass: HomeAssistant,
    card_index: CardIndex,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In enforce mode the whole description is refused for a hidden entity
    its new card names."""
    hass.states.async_set("light.bed", "on")
    hass.states.async_set("light.desk", "on")
    config_dir = tmp_path / "visibility"
    config_dir.mkdir()
    save_visibility_config(
        config_dir, VisibilityConfig(enabled=True, deny_entity_ids=["light.bed"])
    )
    monkeypatch.setattr(resolver, "get_data_dir", lambda: config_dir)

    described = await describe_mod.describe_card_response(component_core_client, "tile")

    assert described["new_card"] == {"type": "tile", "entity": "light.desk"}


def test_a_card_that_answers_after_the_wait_keeps_the_page_that_loaded_it(
    definitions: cd.CardDefinitions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a slow board a card's first description outlasts the wait. Making
    the page again for the next call meets the same wait every time."""
    definitions.card_types()
    loaded: list[str] = []
    load = HostedPage.load

    def counted(page: HostedPage, script: str) -> None:
        loaded.append(script)
        load(page, script)

    monkeypatch.setattr(HostedPage, "load", counted)
    with monkeypatch.context() as slow:
        slow.setattr(HostedPage, "settle", lambda page, seconds=0.0: None)
        with pytest.raises(TimeoutError):
            definitions.describe("clock")

    described = definitions.describe("clock")

    assert described is not None
    assert described["type"] == "clock"
    assert loaded == []


def test_an_editor_that_answers_after_the_wait_keeps_the_page_that_loaded_it(
    definitions: cd.CardDefinitions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The card answers in time and its editor does not. The page is kept for
    the next call, as it is when the card itself is late."""
    definitions.card_types()
    loaded: list[str] = []
    asked: list[str] = []
    load, call, settle = HostedPage.load, HostedPage.call, HostedPage.settle

    def counted(page: HostedPage, script: str) -> None:
        loaded.append(script)
        load(page, script)

    def noted(page: HostedPage, name: str, argument: Any = None) -> Any:
        asked.append(name)
        return call(page, name, argument)

    def until_the_editor_is_asked(page: HostedPage, *waits: float) -> None:
        if "__takenOf" not in asked:
            settle(page, *waits)

    monkeypatch.setattr(HostedPage, "load", counted)
    with monkeypatch.context() as slow:
        slow.setattr(HostedPage, "call", noted)
        slow.setattr(HostedPage, "settle", until_the_editor_is_asked)
        with pytest.raises(TimeoutError):
            definitions.describe("clock")

    described = definitions.describe("clock")

    assert "__takenOf" in asked
    assert described is not None
    assert described["type"] == "clock"
    assert loaded == []


def test_a_late_card_answer_is_not_taken_for_the_next_card(
    definitions: cd.CardDefinitions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card that ran out of time answers while the next card is described,
    and that description must not get the late card's config."""
    before = definitions.describe("tile")
    with monkeypatch.context() as slow:
        slow.setattr(HostedPage, "settle", lambda page, seconds=0.0: None)
        with pytest.raises(TimeoutError):
            definitions.describe("clock")

    assert definitions.describe("tile") == before


async def test_describe_unknown_card_type_lists_the_real_ones(
    card_index: CardIndex, component_core_client: HomeAssistantClient
) -> None:
    with pytest.raises(ToolError) as err:
        await describe_mod.describe_card_response(component_core_client, "tyle")

    assert "VALIDATION_FAILED" in str(err.value)
    assert "tile" in str(err.value)
    assert "Unknown type encountered: tyle" in str(err.value)


async def test_a_custom_card_whose_resource_did_not_load_is_answered_with_why(
    hass: HomeAssistant,
    card_index: CardIndex,
    installed_custom_card: InstallCustomCard,
    component_core_client: HomeAssistantClient,
) -> None:
    await installed_custom_card("gone-card")
    await hass.async_add_executor_job(
        Path(hass.config.path("www", "gone-card.js")).unlink
    )

    with pytest.raises(ToolError) as err:
        await describe_mod.describe_card_response(
            component_core_client, "custom:gone-card"
        )

    message = json.loads(str(err.value))["error"]["message"]
    assert "gone-card.js" in message


async def test_describe_while_the_index_builds_is_a_timeout(
    hass: HomeAssistant,
    card_index: CardIndex,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first describe after a start outlasts the command wait: the caller
    gets a timeout to retry on, and the index goes on building."""
    card_index.frontend.hold()
    with monkeypatch.context() as short_budget:
        short_budget.setattr(cd, "CARD_WORK_SECONDS", 0.05)
        with pytest.raises(ToolError) as err:
            await describe_mod.describe_card_response(component_core_client, "tile")
    assert "TIMEOUT_OPERATION" in str(err.value)

    card_index.frontend.release()
    assert await cd.async_get_definitions(hass, timeout=10) is not None
    described = await describe_mod.describe_card_response(component_core_client, "tile")
    assert described["name"] == card_name("tile")


async def test_describe_with_an_unreadable_frontend_points_to_the_static_guide(
    card_index: CardIndex, component_core_client: HomeAssistantClient
) -> None:
    card_index.frontend.unreadable()

    with pytest.raises(ToolError) as err:
        await describe_mod.describe_card_response(component_core_client, "tile")

    assert "card definitions are unavailable" in str(err.value)
    assert "references/dashboard-cards.md" in str(err.value)


async def test_describe_without_the_component_says_so(
    core_client: HomeAssistantClient,
) -> None:
    with pytest.raises(ToolError) as err:
        await describe_mod.describe_card_response(core_client, "tile")

    assert "COMPONENT_NOT_INSTALLED" in str(err.value)


async def test_describe_timeout_reaches_the_caller_as_a_timeout(
    hass: HomeAssistant,
    card_index: CardIndex,
    stalled_card_refresh: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the index loaded, a describe that outlasts its budget is a timeout
    to retry, not an unavailable index."""
    assert await cd.async_get_definitions(hass, timeout=10) is not None
    monkeypatch.setattr(cd, "CARD_WORK_SECONDS", 0.05)

    with pytest.raises(ToolError) as err:
        await describe_mod.describe_card_response(component_core_client, None)

    assert "TIMEOUT_OPERATION" in str(err.value)


async def test_a_slow_custom_refresh_still_lists_the_builtin_cards(
    card_index: CardIndex,
    stalled_card_refresh: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cd, "CUSTOM_WAIT_SECONDS", 0.05)

    result = await describe_mod.describe_card_response(component_core_client, None)

    assert {"tile", "entities"} <= {card["type"] for card in result["card_types"]}
    assert result["custom_status"]["state"] == "loading"


async def test_describe_drops_a_stale_handshake_after_unknown_command(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A downgraded component must not keep routing describe to a command Core
    no longer registers."""
    monkeypatch.delitem(hass.data["websocket_api"], "ha_mcp_tools/dashboard_cards")
    invalidated = MagicMock(wraps=describe_mod.invalidate_caps)
    monkeypatch.setattr(describe_mod, "invalidate_caps", invalidated)

    with pytest.raises(ToolError):
        await describe_mod.describe_card_response(component_core_client, "tile")

    invalidated.assert_called_once_with(component_core_client)


# --- custom cards ----------------------------------------------------------


def test_resource_urls_map_to_files_inside_www(tmp_path: Path) -> None:
    www = tmp_path / "www"
    assert cc.resource_path(tmp_path, "/hacsfiles/mushroom/mushroom.js?hacstag=1") == (
        (www / "community" / "mushroom" / "mushroom.js").resolve()
    )
    assert cc.resource_path(tmp_path, "/local/cards/my%20card.js") == (
        (www / "cards" / "my card.js").resolve()
    )
    for url in (
        "/local/../secrets.yaml",
        "/hacsfiles/../../configuration.js",
        "/local/styles.css",
        "https://cdn.example.com/card.js",
    ):
        assert cc.resource_path(tmp_path, url) is None, url


@pytest.mark.usefixtures("fresh_card_state")
def test_a_card_finds_the_templates_its_dashboard_defines(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """#3407: button-card reads ``button_card_templates`` from the dashboard the
    frontend holds (``hui-root``), so a template defined there is not missing;
    one defined nowhere is, in the card's own words."""
    # button-card v7.1.1's own getLovelace(), as JavaScript
    # (custom-cards/button-card, src/helpers.ts at tag v7.1.1).
    get_lovelace = """
function getLovelace() {
  let root = document.querySelector('home-assistant');
  root = root && root.shadowRoot;
  root = root && root.querySelector('home-assistant-main');
  root = root && root.shadowRoot;
  root = root && root.querySelector('app-drawer-layout partial-panel-resolver, ha-drawer partial-panel-resolver');
  root = (root && root.shadowRoot) || root;
  root = root && root.querySelector('ha-panel-lovelace');
  root = root && root.shadowRoot;
  root = root && root.querySelector('hui-root');
  if (root) {
    const ll = root.lovelace;
    ll.current_view = root?._curView ?? 0;
    return ll;
  }
  return null;
}
"""
    lookup = (
        "var ll = getLovelace();"
        "var templates = (ll && ll.config.button_card_templates) || {};"
        "[].concat(c.template || []).forEach(function (t) {"
        '  if (!templates[t]) throw new Error("Button-card template \'" + t'
        '    + "\' is missing!"); });'
    )
    card = card_file(tmp_path / "button-card.js", "button-card", lookup)
    card.write_text(get_lovelace + card.read_text(encoding="utf-8"), encoding="utf-8")
    page_cards.refresh([card])
    config = {
        "button_card_templates": {"hw_statistik": {"color": "red"}},
        **_views(
            {"type": "custom:button-card", "template": "hw_statistik"},
            {"type": "custom:button-card", "template": ["hw_statistik", "nowhere"]},
        ),
    }

    assert definitions.validate(config, page_cards) == [
        (
            "views[0].cards[1] (custom:button-card): "
            "Button-card template 'nowhere' is missing!"
        )
    ]


@pytest.mark.usefixtures("fresh_card_state")
def test_a_custom_cards_message_reaches_the_save_as_the_frontend_shows_it(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """What a card's ``setConfig`` throws is the error card's text, unchanged."""
    never = "At path: colour -- Expected a value of type `never`, but received: `1`"
    page_cards.refresh(
        [
            card_file(
                tmp_path / "my-card.js",
                "my-card",
                "if (c.fail) throw new Error(c.fail);",
            )
        ]
    )
    cards = [{"type": "custom:my-card", "fail": never}, {"type": "custom:my-card"}]

    warnings = definitions.validate(_views(*cards), page_cards)

    assert warnings == [f"views[0].cards[0] (custom:my-card): {never}"]


@pytest.mark.usefixtures("fresh_card_state")
def test_custom_cards_report_their_own_problems_and_unknown_ones_are_named(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    page_cards.refresh(
        [
            card_file(tmp_path / "good.js", "good-card"),
            card_file(
                tmp_path / "picky.js",
                "picky-card",
                "throw new Error('picky-card needs an entity');",
            ),
        ]
    )
    cards = [
        {"type": "custom:good-card"},
        {"type": "custom:picky-card"},
        {"type": "custom:not-installed-card"},
    ]

    warnings = definitions.validate(_views(*cards), page_cards)

    assert warnings == [
        "views[0].cards[1] (custom:picky-card): picky-card needs an entity",
        (
            "views[0].cards[2] (custom:not-installed-card): "
            "Custom element doesn't exist: not-installed-card."
        ),
    ]


@pytest.mark.usefixtures("fresh_card_state")
def test_an_unknown_custom_card_is_not_reported_when_a_resource_could_not_run(
    tmp_path: Path, page_cards: cc.CustomCards, definitions: cd.CardDefinitions
) -> None:
    """A resource that did not run may have defined the card: the save names
    that resource instead of calling the card missing."""
    broken = tmp_path / "broken.js"
    broken.write_text("invalid code", encoding="utf-8")
    page_cards.refresh([broken])
    cards = [{"type": "custom:maybe-in-the-broken-resource"}]

    [notice] = definitions.validate(_views(*cards), page_cards)

    assert notice.startswith("1 custom card not checked (first at views[0].cards[0])")
    assert str(broken) in notice
    assert "doesn't exist" not in notice


def test_removed_resources_are_unloaded(
    tmp_path: Path, custom_cards: cc.CustomCards
) -> None:
    card = card_file(tmp_path / "a-card.js", "a-card")
    custom_cards.refresh([card])
    assert custom_cards.describe("a-card") is not None

    custom_cards.refresh([])

    assert custom_cards.describe("a-card") is None


def test_deleted_resource_files_are_evicted(
    tmp_path: Path, custom_cards: cc.CustomCards
) -> None:
    card = card_file(tmp_path / "deleted.js", "a-card")
    custom_cards.refresh([card])
    assert custom_cards.describe("a-card") is not None

    card.unlink()
    custom_cards.refresh([card])  # The resource registration still exists.

    assert custom_cards.describe("a-card") is None
    assert custom_cards.status()["state"] == "partial"


def test_capacity_skipped_resources_retry_without_file_changes(
    tmp_path: Path, custom_cards: cc.CustomCards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cc, "BUNDLE_MEMORY", _PER_CARD)
    monkeypatch.setattr(cc, "TOTAL_MEMORY", _PER_CARD)  # room for one card
    files = [card_file(tmp_path / f"{tag}.js", tag) for tag in ("a-card", "b-card")]

    custom_cards.refresh(files)
    assert custom_cards.describe("b-card") is None
    assert custom_cards.status()["state"] == "partial"

    custom_cards.refresh(files[1:])  # the first one's room is free again

    assert custom_cards.describe("b-card") is not None


def test_bundle_admission_reserves_room_for_later_heap_growth(
    tmp_path: Path, custom_cards: cc.CustomCards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each card is admitted at its full heap allowance, not at what it uses
    now, so two cards using little still leave no room for a third."""
    monkeypatch.setattr(cc, "BUNDLE_MEMORY", _PER_CARD)
    monkeypatch.setattr(cc, "TOTAL_MEMORY", _PER_CARD * 5 // 2)
    tags = ("a-card", "b-card", "c-card")

    custom_cards.refresh([card_file(tmp_path / f"{tag}.js", tag) for tag in tags])

    loaded = [custom_cards.describe(tag) is not None for tag in tags]
    assert loaded == [True, True, False]


def test_failed_resources_stay_cached_but_a_type_change_reloads(
    tmp_path: Path,
    custom_cards: cc.CustomCards,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A card that only runs as an ES module fails as a script: that failure is
    not retried on every request, but re-registering it as a module loads it."""
    path = tmp_path / "module-card.js"
    path.write_text(
        "void import.meta;\n"
        "class Card extends HTMLElement { setConfig(c) {} }\n"
        "customElements.define('a-card', Card);\n",
        encoding="utf-8",
    )

    def failed_loads() -> int:
        return sum("did not load" in record.getMessage() for record in caplog.records)

    with caplog.at_level(logging.DEBUG, logger=cc.__name__):
        custom_cards.refresh([path])
        custom_cards.refresh([path])
        assert failed_loads() == 1
        assert custom_cards.describe("a-card") is None

        custom_cards.refresh([path], {path})

    assert custom_cards.describe("a-card") is not None


def test_oversized_card_files_are_not_run(
    tmp_path: Path, custom_cards: cc.CustomCards, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = card_file(tmp_path / "small-card.js", "small-card")
    big = card_file(tmp_path / "huge-card.js", "huge-card")
    big.write_text(big.read_text(encoding="utf-8") + "// padding\n", encoding="utf-8")
    monkeypatch.setattr(cc, "MAX_SOURCE_BYTES", small.stat().st_size)

    custom_cards.refresh([small, big])

    assert custom_cards.describe("small-card") is not None
    assert custom_cards.describe("huge-card") is None
    assert custom_cards.status()["state"] == "partial"


def test_engine_calls_skip_quickjs_full_garbage_collection(
    tmp_path: Path,
    custom_cards: cc.CustomCards,
    page_cards: cc.CustomCards,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """quickjs-ng's ``run_gc`` default runs ``gc.collect()`` under the GIL on
    every call, which stalls Home Assistant's event loop (#2744)."""
    import quickjs

    with counted_context_calls(monkeypatch, "gc") as collections:
        definitions = real_definitions()
        definitions.describe("tile")
        card = card_file(tmp_path / "a-card.js", "a-card")
        page_cards.refresh([card])
        definitions.validate(_views({"type": "custom:a-card", "x": 1}), page_cards)
        custom_cards.refresh([card])
        custom_cards.describe("a-card")
        assert collections == []

        quickjs.Function("f", "function f() { return 1; }", own_executor=True)()
        assert collections == ["gc"]
