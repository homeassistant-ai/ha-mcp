"""Generate the derived locale catalogs from the canonical settings catalogs.

The canonical store is ``src/ha_mcp/settings_ui/locales/<code>.json`` — one
file per language holding every translatable string, including the add-on
option strings under ``addon.<key>.*`` / ``addon_stable.<key>.*`` and the
strings shared with the settings UI under ``features.<key>.*``,
``advanced.<key>.*`` and ``backup.fields.<key>.*``. The derived catalogs stay
committed at the fixed paths Supervisor and the web UI read them from:

- ``homeassistant-addon/translations/<code>.yaml``
- ``homeassistant-addon-dev/translations/<code>.yaml``
- the ``FEATURE_META`` block in
  ``src/ha_mcp/settings_ui/settings_js/05_feature_flags.js``

Each add-on flavor's key list comes from its own ``config.yaml`` ``schema:``,
so the two flavors project different subsets of the one canonical store. Per
key and field the text is resolved in override order:

1. ``addon_<flavor>.<key>.<name|description>`` — flavor-specific wording
2. ``features.<key>.<label|help>`` — strings shared with the settings UI
3. ``addon.<key>.<name|description>`` — add-on-only options
4. ``advanced.<key>.<label|help>`` and ``backup.fields.<key>.<label|help>`` —
   the settings UI's own rows for an option it also shows

A locale that lacks a key falls back to English, mirroring the settings UI's
own per-key fallback, so every generated catalog is structurally complete.
An option whose schema type carries a range (``int(0,32)``) gets
``common.range`` appended to its description. A nested group's options are
keyed ``<group>.<option>`` and written under the group's ``fields``.

Best-effort locales are still generated when their canonical catalog is valid.
If one is invalid, generation uses an empty override map (therefore English
fallback), and ``--check`` reports any best-effort output drift as a warning
instead of returning failure.

``FEATURE_META`` (the settings UI's English fallback for feature rows, and
the row order) is generated from ``en.json``'s ``features.*`` keys between
marker comments in ``settings_js/05_feature_flags.js``.

Usage::

    python scripts/generate_locales.py          # rewrite the derived files
    python scripts/generate_locales.py --check  # exit 1 naming stale files
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from ha_mcp.settings_ui.i18n import _validate_string_map
from ha_mcp.settings_ui.locale_policy import is_best_effort_locale

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCALES_DIR = REPO_ROOT / "src" / "ha_mcp" / "settings_ui" / "locales"
SETTINGS_JS = (
    REPO_ROOT / "src" / "ha_mcp" / "settings_ui" / "settings_js" / "05_feature_flags.js"
)
ADDON_FLAVORS = {
    "stable": REPO_ROOT / "homeassistant-addon",
    "dev": REPO_ROOT / "homeassistant-addon-dev",
}

FEATURE_META_BEGIN = "// FEATURE_META:BEGIN GENERATED (scripts/generate_locales.py)"
FEATURE_META_END = "// FEATURE_META:END GENERATED"

_FEATURE_KEY_RE = re.compile(r"^features\.([a-z0-9_]+)\.label$")
_SCHEMA_RANGE_RE = re.compile(r"^(?:int|float)\(([^,]+),([^)]+)\)\??$")


def _validate_best_effort_messages(
    value: object, *, context: str, path: Path
) -> dict[str, str]:
    """Drop invalid entries while retaining valid best-effort translations."""
    if not isinstance(value, dict):
        return _validate_string_map(value, context=context)

    result: dict[str, str] = {}
    for key, text in value.items():
        try:
            result.update(_validate_string_map({key: text}, context=context))
        except ValueError as exc:
            entry = (
                f"{context}.{key}" if isinstance(key, str) else f"{context}[{key!r}]"
            )
            print(
                f"::warning file={path}::Ignoring invalid best-effort locale "
                f"entry {entry}: {exc}",
                file=sys.stderr,
            )
    return result


def load_catalogs() -> dict[str, dict[str, str]]:
    """Every canonical catalog's ``messages`` section, keyed by locale code.

    Validated with the runtime loader's own ``_validate_string_map`` so a
    malformed catalog fails here with the file named, not as a raw exception
    from deep inside the YAML emitter.
    """
    catalogs: dict[str, dict[str, str]] = {}
    for path in sorted(LOCALES_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"{path.name} must contain a JSON object")
            context = f"{path.name}.messages"
            messages = data.get("messages")
            if is_best_effort_locale(path.stem):
                catalogs[path.stem] = _validate_best_effort_messages(
                    messages, context=context, path=path
                )
            else:
                catalogs[path.stem] = _validate_string_map(messages, context=context)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            if not is_best_effort_locale(path.stem):
                raise
            print(
                f"::warning file={path}::Using English fallback for best-effort "
                f"locale {path.stem} because its catalog is invalid: {exc}",
                file=sys.stderr,
            )
            catalogs[path.stem] = {}
    if "en" not in catalogs:
        raise SystemExit(f"no en.json in {LOCALES_DIR}")
    return catalogs


def schema(addon_dir: Path) -> dict[str, Any]:
    """One flavor's ``config.yaml`` ``schema:``, in schema order.

    A value is a type string, or a mapping of them for a nested group.
    """
    config = yaml.safe_load((addon_dir / "config.yaml").read_text(encoding="utf-8"))
    return {
        key: value if isinstance(value, dict) else str(value)
        for key, value in config["schema"].items()
    }


def range_sentence(
    messages: dict[str, str], english: dict[str, str], schema_type: str
) -> str:
    """``common.range`` filled from an ``int(min,max)`` schema type, or "".

    The catalog sentences leave ranges out; the settings UI renders them
    from the same metadata the schema is generated from.
    """
    match = _SCHEMA_RANGE_RE.match(schema_type)
    if match is None:
        return ""
    template = messages.get("common.range", english["common.range"])
    return template.replace("{min}", match.group(1)).replace("{max}", match.group(2))


def feature_keys_in_order(english: dict[str, str]) -> list[str]:
    """The ``features.<key>`` set in ``en.json`` order — also the UI row order."""
    return [
        match.group(1)
        for key in english
        if (match := _FEATURE_KEY_RE.match(key)) is not None
    ]


def resolve_text(
    messages: dict[str, str],
    english: dict[str, str],
    flavor: str,
    key: str,
    field: str,
) -> str:
    """One (key, field) string for one locale, English as the final fallback."""
    ui_field = "label" if field == "name" else "help"
    candidates = (
        f"addon_{flavor}.{key}.{field}",
        f"features.{key}.{ui_field}",
        f"addon.{key}.{field}",
        f"advanced.{key}.{ui_field}",
        f"backup.fields.{key}.{ui_field}",
    )
    # Locale-then-English per candidate, not all-locale-then-all-English: a
    # flavor override that the locale has not translated yet must fall back
    # to the override's ENGLISH — content-correct wording beats a localized
    # generic that lacks the flavor-specific instructions. The pipeline
    # fills the override's translation on its next run.
    for candidate in candidates:
        if candidate in messages:
            return messages[candidate]
        if candidate in english:
            return english[candidate]
    raise SystemExit(
        f"no canonical string for add-on option {key!r} field {field!r} — add "
        f"addon.{key}.{field} (or features.{key}.{ui_field}, "
        f"advanced.{key}.{ui_field} or backup.fields.{key}.{ui_field}) to en.json"
    )


def _option_text(
    flavor: str,
    key: str,
    schema_type: str | dict[str, Any],
    messages: dict[str, str],
    english: dict[str, str],
) -> dict[str, Any]:
    """One option's name and description; a group's also carries its ``fields``."""
    text: dict[str, Any] = {
        "name": resolve_text(messages, english, flavor, key, "name"),
        "description": resolve_text(messages, english, flavor, key, "description"),
    }
    if isinstance(schema_type, dict):
        text["fields"] = {
            child: _option_text(flavor, f"{key}.{child}", kind, messages, english)
            for child, kind in schema_type.items()
        }
        return text
    text["description"] = " ".join(
        part
        for part in (
            text["description"],
            range_sentence(messages, english, schema_type),
        )
        if part
    )
    return text


def addon_yaml(
    flavor: str,
    option_schema: dict[str, Any],
    messages: dict[str, str],
    english: dict[str, str],
    code: str,
) -> str:
    """The full text of one flavor's ``translations/<code>.yaml``."""
    configuration = {
        key: _option_text(flavor, key, schema_type, messages, english)
        for key, schema_type in option_schema.items()
    }
    body: str = yaml.safe_dump(
        {"configuration": configuration},
        allow_unicode=True,
        sort_keys=False,
        width=80,
    )
    return (
        "---\n"
        f"# GENERATED FILE — do not edit. Translations live in\n"
        f"# src/ha_mcp/settings_ui/locales/{code}.json (keys addon.*, "
        "features.*, advanced.*,\n"
        f"# backup.fields.*, addon_{flavor}.*); regenerate with: "
        "python scripts/generate_locales.py\n" + body
    )


def feature_meta_block(english: dict[str, str]) -> str:
    """The generated ``FEATURE_META`` region for the settings script.

    English fallback for feature rows when the i18n payload lacks a
    ``features.<field>`` key; the object's key order is the row render order
    and follows the ``features.*`` key order in ``en.json``.
    """
    lines = [
        FEATURE_META_BEGIN,
        "// English fallback + row order for the feature toggles. Do not edit:",
        "// the strings and their order come from the features.* keys in",
        "// locales/en.json — edit that file, then run",
        "// scripts/generate_locales.py.",
        "// The master/sub-flag gating these rows describe is enforced by",
        "// config.py:_apply_feature_flag_overrides; the UI dims sub-rows and",
        "// re-renders live when the master toggle flips.",
        "const FEATURE_META = {",
    ]
    for key in feature_keys_in_order(english):
        label = json.dumps(english[f"features.{key}.label"], ensure_ascii=False)
        help_text = json.dumps(english[f"features.{key}.help"], ensure_ascii=False)
        lines += [
            f"  {key}: {{",
            f"    label: {label},",
            f"    help: {help_text},",
            "  },",
        ]
    lines += ["};", FEATURE_META_END]
    return "\n".join(lines)


def settings_js_with_block(block: str) -> str:
    """The ``FEATURE_META`` part file with the marker region replaced by ``block``."""
    text = SETTINGS_JS.read_text(encoding="utf-8")
    begin = text.find(FEATURE_META_BEGIN)
    end = text.find(FEATURE_META_END)
    if begin == -1 or end == -1:
        raise SystemExit(
            f"marker comments not found in {SETTINGS_JS} — expected "
            f"{FEATURE_META_BEGIN!r} and {FEATURE_META_END!r}"
        )
    return text[:begin] + block + text[end + len(FEATURE_META_END) :]


def generated_files() -> dict[Path, str]:
    """Every derived file's full generated content, keyed by path."""
    catalogs = load_catalogs()
    english = catalogs["en"]
    outputs: dict[Path, str] = {}
    for flavor, addon_dir in ADDON_FLAVORS.items():
        option_schema = schema(addon_dir)
        for code, messages in catalogs.items():
            outputs[addon_dir / "translations" / f"{code}.yaml"] = addon_yaml(
                flavor, option_schema, messages, english, code
            )
    outputs[SETTINGS_JS] = settings_js_with_block(feature_meta_block(english))
    return outputs


def _committed_text(path: Path) -> str:
    """Read generated output, tolerating corrupt best-effort locale bytes."""
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeError as exc:
        if not is_best_effort_locale(path.stem):
            raise
        relative = path.relative_to(REPO_ROOT)
        print(
            f"::warning file={relative}::best-effort locale output is not "
            f"valid UTF-8 and will be treated as stale: {exc}",
            file=sys.stderr,
        )
        return ""


def check() -> int:
    """Exit 1 naming every derived file that no longer matches the canon."""
    stale: list[str] = []
    best_effort_stale: list[str] = []
    for path, content in generated_files().items():
        committed = _committed_text(path)
        if committed != content:
            relative = str(path.relative_to(REPO_ROOT))
            if is_best_effort_locale(path.stem):
                print(
                    f"::warning file={relative}::best-effort locale output is "
                    "out of sync; run python scripts/generate_locales.py to refresh it",
                    file=sys.stderr,
                )
                best_effort_stale.append(relative)
            else:
                stale.append(relative)
            diff = difflib.unified_diff(
                committed.splitlines()[:20],
                content.splitlines()[:20],
                lineterm="",
                n=1,
            )
            print("\n".join(list(diff)[:12]), file=sys.stderr)
    if stale:
        print(
            "derived locale catalogs are out of sync with the canonical "
            f"store: {stale}. Run: python scripts/generate_locales.py",
            file=sys.stderr,
        )
        return 1
    if best_effort_stale:
        print(
            "strict derived locale catalogs are in sync; best-effort locale "
            f"drift was reported above for: {best_effort_stale}"
        )
        return 0
    print("derived locale catalogs are in sync")
    return 0


def write() -> int:
    changed = 0
    for path, content in generated_files().items():
        if _committed_text(path) != content:
            path.write_text(content, encoding="utf-8", newline="\n")
            changed += 1
            print(f"wrote {path.relative_to(REPO_ROOT)}")
    print(f"{changed} file(s) updated")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the derived files match instead of writing them",
    )
    args = parser.parse_args()
    return check() if args.check else write()


if __name__ == "__main__":
    raise SystemExit(main())
