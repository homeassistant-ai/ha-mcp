"""Warning priority and coverage regressions on a real card-definition index."""

from pathlib import Path

import pytest

from .._card_definitions_core import card_file, cc, cd
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import page_cards as page_cards


@pytest.fixture
def broken_card(tmp_path: Path, page_cards: cc.CustomCards) -> cc.CustomCards:
    page_cards.refresh(
        [
            card_file(
                tmp_path / "button.js",
                "button-card",
                "throw new TypeError('missing panel');",
            )
        ]
    )
    return page_cards


def test_inconclusive_notices_cannot_displace_schema_findings(
    definitions: cd.CardDefinitions, broken_card: cc.CustomCards
) -> None:
    cards = (
        [{"type": "custom:button-card"}] * 7
        + [{"type": "tile", "entity": "light.test", "colour": "red"}] * 19
        + [{"type": "tyle"}]
    )
    warnings = definitions.validate({"views": [{"cards": cards}]}, broken_card)
    assert sum("'colour'" in warning for warning in warnings) == 19
    assert any("Unknown type encountered: tyle" in warning for warning in warnings)
    # The inconclusive notice is coverage, like the cards not checked: it
    # follows the findings and takes none of their places.
    assert not any(warning.startswith("...and ") for warning in warnings)
    assert "inconclusive (TypeError: missing panel)" in warnings[-1]


def test_identical_inconclusive_notices_are_grouped_without_losing_the_error(
    definitions: cd.CardDefinitions, broken_card: cc.CustomCards
) -> None:
    warnings = definitions.validate(
        {"views": [{"cards": [{"type": "custom:button-card"}] * 25}]}, broken_card
    )
    assert len(warnings) == 1
    assert "25 cards" in warnings[0] and "views[0].cards[0]" in warnings[0]
    assert "TypeError: missing panel" in warnings[0] and "inconclusive" in warnings[0]


class _CardClock:
    """A clock that moves one second each time it is read."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


def test_unchecked_card_count_survives_warning_cap(
    definitions: cd.CardDefinitions,
    broken_card: cc.CustomCards,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cards = [{"type": "tile", "entity": "light.test", "colour": "red"}] * 22 + [
        {"type": "custom:button-card"}
    ] * 2
    config = {"views": [{"cards": cards}]}
    monkeypatch.setattr(cd, "CARD_CHECK_SECONDS", 22)

    warnings = definitions.validate(config, broken_card, clock=_CardClock())

    where = "views[0].cards[21]"
    assert warnings[-1] == f"3 cards not checked (time budget), first at {where}"
    assert warnings[-2] == "...and 1 more card diagnostic"
