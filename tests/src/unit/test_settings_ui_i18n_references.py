"""On-screen names are referenced, and Home Assistant's languages all fit.

A sentence that tells the reader to click a button names it by reference
(``[%key:actions.restart_addon%]``), so it always shows the button's own text.
Copied names drifted: a translator, human or machine, has no way to see that
the copy and the button are the same thing.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import hass_frontend
import pytest
from homeassistant.generated.languages import LANGUAGES

from ha_mcp.settings_ui.i18n import (
    CATALOGS,
    LOCALES_DIR,
    build_payload,
    load_catalogs,
    normalize_locale,
)

_ENGLISH = json.loads((LOCALES_DIR / "en.json").read_text("utf-8"))["messages"]
_QUOTED_RE = re.compile(r'"([^"]+)"|“([^”]+)”|>([^<>]+)</')


def _without_note(label: str) -> str:
    """``Enable beta features (master)`` is also quoted without its note."""
    return re.sub(r"\s*\([^)]*\)$", "", label)


def test_english_references_a_label_instead_of_copying_it() -> None:
    labels = {
        spelling: key
        for key, text in _ENGLISH.items()
        for spelling in (text, _without_note(text))
    }
    copied = {
        key: f"write [%key:{labels[name]}%] instead of {name!r}"
        for key, text in _ENGLISH.items()
        for groups in _QUOTED_RE.findall(re.sub(r"<(?!/)[^>]*>", ">", text))
        if (name := "".join(groups)) in labels
    }
    for tab in (key for key in _ENGLISH if key.startswith("tabs.")):
        named = re.compile(rf"\b{re.escape(_ENGLISH[tab])} tab\b")
        copied |= {
            key: f"write [%key:{tab}%] for the tab"
            for key, text in _ENGLISH.items()
            if named.search(text)
        }
    assert copied == {}


@pytest.mark.parametrize("locale", sorted(CATALOGS))
def test_the_page_shows_the_label_itself(locale: str) -> None:
    messages = build_payload(locale)["messages"]
    assert messages["actions.restart_addon"] in messages["notice.restart.addon"]
    assert not [key for key, text in messages.items() if "[%key:" in text]


def _write(directory: Path, locale: str, messages: dict[str, str]) -> None:
    catalog = {"meta": {"native_name": locale, "dir": "ltr"}, "messages": messages}
    (directory / f"{locale}.json").write_text(json.dumps(catalog), encoding="utf-8")


def test_a_reference_follows_what_the_locale_translates(tmp_path: Path) -> None:
    """An untranslated label or sentence still matches the page around it."""
    _write(tmp_path, "en", {"stop": "Stop", "hint": 'Click "[%key:stop%]".'})
    _write(tmp_path, "de", {"hint": "Klicke „[%key:stop%]“."})
    _write(tmp_path, "fr", {"stop": "Arrêter"})
    catalogs = load_catalogs(tmp_path)

    assert build_payload("de", catalogs)["messages"]["hint"] == "Klicke „Stop“."
    assert build_payload("fr", catalogs)["messages"]["hint"] == 'Click "Arrêter".'


def test_a_translation_english_no_longer_has_is_not_shown(tmp_path: Path) -> None:
    """Its reference may name a label that is gone too, and must not matter."""
    _write(tmp_path, "en", {"stop": "Stop"})
    _write(tmp_path, "de", {"stop": "Stopp", "old": "Klicke „[%key:gone%]“."})
    catalogs = load_catalogs(tmp_path)

    assert build_payload("de", catalogs)["messages"] == {"stop": "Stopp"}


@pytest.mark.parametrize(
    ("english", "german", "reason"),
    [
        ({"hint": "[%key:gone%]"}, {}, "must name an existing message"),
        (
            {"a": "[%key:b%]", "b": "[%key:c%]", "c": "x"},
            {},
            "has no reference itself",
        ),
        (
            {"stop": "Stop", "hint": "Click [%key:stop%]"},
            {"hint": "Klicke Stopp"},
            "placeholders",
        ),
        (
            {"stop": "Stop", "hint": "[%key:stop%], [%key:stop%]"},
            {"hint": "[%key:stop%], [%key: stop%]"},
            "placeholders",
        ),
        ({"stop": "Stop"}, {"stop": "[%key:stop] neu"}, "placeholders"),
        ({"stop": "Stop", "hint": "Click [% key:stop]"}, {}, "damaged reference"),
    ],
    ids=[
        "unknown",
        "chained",
        "dropped",
        "damaged repeat",
        "damaged label",
        "damaged English",
    ],
)
def test_a_broken_reference_is_refused_at_load(
    tmp_path: Path, english: dict[str, str], german: dict[str, str], reason: str
) -> None:
    _write(tmp_path, "en", english)
    _write(tmp_path, "de", german)
    with pytest.raises(ValueError, match=reason):
        load_catalogs(tmp_path)


def test_every_home_assistant_language_resolves_to_its_own_catalog() -> None:
    """The next language a contributor brings must not need code of ours."""
    every_language: dict[str, dict[str, Any]] = {code.lower(): {} for code in LANGUAGES}
    resolved = {code: normalize_locale(code, every_language) for code in LANGUAGES}
    assert resolved == {code: code.lower() for code in LANGUAGES}


def test_text_direction_matches_home_assistant() -> None:
    """Home Assistant's frontend carries the direction with each language."""
    app = next((hass_frontend.where() / "frontend_latest").glob("app.*.js")).read_text(
        "utf-8"
    )
    right_to_left = set(
        re.findall(r'"?([A-Za-z0-9-]+)"?:\{"?nativeName"?:"[^"]+","?isRTL"?:', app)
    )
    assert "he" in right_to_left, "the frontend's language metadata changed its shape"
    ours = {code for code, item in CATALOGS.items() if item["meta"]["dir"] == "rtl"}
    offered = {code.lower() for code in LANGUAGES}
    assert ours & offered == {code.lower() for code in right_to_left} & set(CATALOGS)
