"""Left-to-right text keeps its order inside a right-to-left catalog.

In a right-to-left paragraph the Unicode bidirectional algorithm moves the
punctuation and digits at the edge of a left-to-right token to the other side:
``https://`` shows as ``//:https`` and ``2001:db8:5::/48`` as
``db8:5::/48:2001``. ``locale_rules.isolate_ltr_runs`` puts such a token
between U+2066 and U+2069 so it renders as written; the sync applies it to
what it writes for a right-to-left locale, and these tests hold the settings
and component catalogs on disk to the same rule.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
isolate_ltr_runs = importlib.import_module("locale_rules").isolate_ltr_runs

_SETTINGS = _REPO_ROOT / "src" / "ha_mcp" / "settings_ui" / "locales"
_COMPONENT = _REPO_ROOT / "custom_components" / "ha_mcp_tools" / "translations"


def _rtl_locales() -> list[str]:
    return sorted(
        path.stem
        for path in _SETTINGS.glob("*.json")
        if json.loads(path.read_text("utf-8"))["meta"]["dir"] == "rtl"
    )


def _strings(value: object, prefix: str = "") -> dict[str, str]:
    if isinstance(value, dict):
        return {
            key: text
            for name, item in value.items()
            for key, text in _strings(item, f"{prefix}{name}.").items()
        }
    return {prefix.rstrip("."): value} if isinstance(value, str) else {}


def test_right_to_left_catalogs_are_discovered() -> None:
    assert {"he", "ar"} <= set(_rtl_locales())


@pytest.mark.parametrize("locale", _rtl_locales())
def test_a_right_to_left_catalog_shows_left_to_right_text_as_written(
    locale: str,
) -> None:
    catalogs = {"settings": _SETTINGS / f"{locale}.json"}
    if (_COMPONENT / f"{locale}.json").exists():
        catalogs["component"] = _COMPONENT / f"{locale}.json"
    reordered = {
        f"{surface}:{key}": fixed
        for surface, path in catalogs.items()
        for key, text in _strings(json.loads(path.read_text("utf-8"))).items()
        if (fixed := isolate_ltr_runs(text)) != text
    }
    assert reordered == {}


# Every plain token up to the kept-span rows was rendered in Chromium inside a
# dir="rtl" Hebrew or Arabic sentence: the wrapped ones showed reordered, the
# unchanged ones as written (a line break ends the bidi paragraph, so each
# line counts alone). A number on its own (the ranges) is left to the
# paragraph's own reading order whichever way it draws them; beside a
# left-to-right word it is part of that phrase.
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("למשל 2001:db8:5::/48 כאן", "למשל \u20662001:db8:5::/48\u2069 כאן"),
        ("משאב skill:// שלו", "משאב \u2066skill://\u2069 שלו"),
        ("משאב skill://", "משאב \u2066skill://\u2069"),
        ("::/0 בלבד", "\u2066::/0\u2069 בלבד"),
        ("כתובת [::1] מקומית", "כתובת \u2066[::1]\u2069 מקומית"),
        ("פורט כמו :8123 או", "פורט כמו \u2066:8123\u2069 או"),
        ("הוספת ::/0.", "הוספת \u2066::/0\u2069."),
        ("כתובת fe80:: מקומית", "כתובת \u2066fe80::\u2069 מקומית"),
        ("בכתובת (/api/webhook/...).", "בכתובת (\u2066/api/webhook/...\u2069)."),
        ("ב-http:// בלבד", "ב-\u2066http://\u2069 בלבד"),
        ("הוסיפו -v לפקודה", "הוסיפו \u2066-v\u2069 לפקודה"),
        ("منفذ مثل :8123 أو", "منفذ مثل \u2066:8123\u2069 أو"),
        (
            "רשתות 2001:db8::/32 fd00::/8 כאן",
            "רשתות \u20662001:db8::/32 fd00::/8\u2069 כאן",
        ),
        (
            "רשתות 2001:db8::/32 (fd00::/8) כאן",
            "רשתות \u20662001:db8::/32 (fd00::/8)\u2069 כאן",
        ),
        ("פתחו (HA) https:// עכשיו", "פתחו \u2066(HA) https://\u2069 עכשיו"),
        (
            "כתובות 127.0.0.1, [::1] בלבד",
            "כתובות \u2066127.0.0.1, [::1]\u2069 בלבד",
        ),
        ("ראו -- http:// -- כאן", "ראו -- \u2066http://\u2069 -- כאן"),
        ("ראו foo://\nbar:// כאן", "ראו \u2066foo://\u2069\n\u2066bar://\u2069 כאן"),
        ("ראו docs/beta.md עכשיו", "ראו docs/beta.md עכשיו"),
        # with unequal « and » counts the mark at the run's edge stays outside;
        # with equal counts the marks go into the isolate
        ("«تهيئة File & YAML Tools» الآن", "«تهيئة File & YAML Tools» الآن"),
        ("راجع «https:// الخاص» الآن", "راجع «\u2066https://\u2069 الخاص» الآن"),
        ("راجع «skill://» الآن", "راجع \u2066«skill://»\u2069 الآن"),
        ("פתחו Home Assistant :8123 כאן", "פתחו Home Assistant :8123 כאן"),
        ("راجع docs/beta.md الآن", "راجع docs/beta.md الآن"),
        ("טווח (fc00::/7) פרטי", "טווח (fc00::/7) פרטי"),
        ("כתובת homeassistant.local:8123 כאן", "כתובת homeassistant.local:8123 כאן"),
        ("נדרש ערך עבור op=1 בשורה", "נדרש ערך עבור op=1 בשורה"),
        ("النطاق 5-600 ثانية", "النطاق 5-600 ثانية"),
        ("טווח 0–32.", "טווח 0–32."),
        # kept spans: inline code, an isolate already placed, emphasis, a link,
        # and a placeholder, whose value counts as left-to-right
        (
            "רק <code>http:// או https://</code> כאן",
            "רק <code>http:// או https://</code> כאן",
        ),
        ("רק \u2066https://\u2069 כאן", "רק \u2066https://\u2069 כאן"),
        ("**שרת HA-MCP** מריץ", "**שרת HA-MCP** מריץ"),
        ("רק **https://** כאן", "רק **\u2066https://\u2069** כאן"),
        (
            "רק <strong>https://</strong> כאן",
            "רק <strong>\u2066https://\u2069</strong> כאן",
        ),
        (
            "ראו [GitHub](https://github.com/x) כאן",
            "ראו [GitHub](https://github.com/x) כאן",
        ),
        ("נדרש ערך עבור op={op} בשורה", "נדרש ערך עבור op={op} בשורה"),
        ("כתובת {host}:8123 כאן", "כתובת {host}:8123 כאן"),
    ],
)
def test_only_text_that_would_reorder_is_isolated(text: str, expected: str) -> None:
    assert isolate_ltr_runs(text) == expected
