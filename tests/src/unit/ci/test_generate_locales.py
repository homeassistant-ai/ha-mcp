"""Unit coverage for ``scripts/generate_locales.py``'s CLI and error paths.

The happy path — committed derived catalogs equal generator output on the
real repo data — is covered by
``test_locale_parity.py::test_derived_catalogs_match_the_canonical_store``.
What lives here is the plumbing CI and contributors actually invoke: the
``--check`` exit codes and the error a contributor hits when an add-on option
has no canonical string.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import generate_locales  # noqa: E402


class TestResolveText:
    def test_override_order_is_flavor_then_features_then_addon_then_ui_rows(
        self,
    ) -> None:
        messages = {
            "addon_stable.opt.description": "stable wording",
            "features.opt.help": "shared wording",
            "addon.opt.description": "addon wording",
            "advanced.opt.help": "advanced row wording",
            "backup.fields.opt.help": "backup row wording",
        }
        assert (
            generate_locales.resolve_text(messages, "stable", "opt", "description")
            == "stable wording"
        )
        del messages["addon_stable.opt.description"]
        assert (
            generate_locales.resolve_text(messages, "stable", "opt", "description")
            == "shared wording"
        )
        del messages["features.opt.help"]
        assert (
            generate_locales.resolve_text(messages, "stable", "opt", "description")
            == "addon wording"
        )
        del messages["addon.opt.description"]
        assert (
            generate_locales.resolve_text(messages, "stable", "opt", "description")
            == "advanced row wording"
        )
        del messages["advanced.opt.help"]
        assert (
            generate_locales.resolve_text(messages, "stable", "opt", "description")
            == "backup row wording"
        )

    def test_untranslated_flavor_override_beats_localized_generic(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A flavor override the locale has not translated yet must project its
        ENGLISH, not the locale's generic features text that lacks the
        flavor-specific instructions."""
        english = {
            "addon_stable.opt.description": "stable-specific English",
            "features.opt.help": "generic English",
        }
        for code, messages in {
            "en": english,
            "de": {"features.opt.help": "generic localized"},
        }.items():
            (tmp_path / f"{code}.json").write_text(json.dumps({"messages": messages}))
        monkeypatch.setattr(generate_locales, "LOCALES_DIR", tmp_path)
        assert (
            generate_locales.resolve_text(
                generate_locales.load_catalogs()["de"], "stable", "opt", "description"
            )
            == "stable-specific English"
        )

    def test_app_page_states_the_schema_range_in_the_reader_language(
        self,
    ) -> None:
        """The catalog sentences leave ranges out, so the app Configuration
        page would show none without this."""
        english = {
            "common.range": "Range {min}–{max}.",
            "addon.limit.name": "Limit",
            "addon.limit.description": "How many.",
            "addon.flag.name": "Flag",
            "addon.flag.description": "On or off.",
        }
        german = {**english, "common.range": "Bereich {min}–{max}."}
        configuration = yaml.safe_load(
            generate_locales.addon_yaml(
                "stable",
                {"limit": "int(0,32)?", "flag": "bool?"},
                german,
                "de",
            )
        )["configuration"]
        assert configuration["limit"]["description"] == "How many. Bereich 0–32."
        assert configuration["flag"]["description"] == "On or off."

    def test_no_app_option_has_a_second_english_text(self) -> None:
        """An ``addon.<key>.*`` text for an option the settings UI also shows
        is a second English text: the two drift apart, and every locale
        translates both."""
        english = generate_locales.load_catalogs()["en"]
        shown_in_ui = {
            key.split(".")[-2]
            for key in english
            if key.endswith(".label")
            and key.startswith(("features.", "advanced.", "backup.fields."))
        }
        duplicates = sorted(
            key
            for key in english
            if key.startswith("addon.") and key.split(".")[1] in shown_in_ui
        )
        assert not duplicates, (
            f"en.json carries app texts the settings UI text already covers: "
            f"{duplicates}. Edit the UI text instead; generate_locales.py "
            "projects it onto the app page."
        )

    def test_missing_canonical_string_names_the_key_to_add(self) -> None:
        with pytest.raises(SystemExit, match=r"addon\.opt\.name"):
            generate_locales.resolve_text({}, "dev", "opt", "name")


class TestCheckCli:
    def test_check_passes_on_the_committed_tree(self) -> None:
        # The same guarantee as the parity test, but through the entry point
        # the CI step and contributors actually run.
        assert generate_locales.check() == 0

    def test_check_fails_naming_a_stale_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        stale = tmp_path / "stale.yaml"
        stale.write_text("old\n", encoding="utf-8")
        monkeypatch.setattr(generate_locales, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(
            generate_locales, "generated_files", lambda: {stale: "new\n"}
        )
        assert generate_locales.check() == 1
        assert "stale.yaml" in capsys.readouterr().err

    def test_main_routes_the_check_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []

        def fake_check() -> int:
            calls.append("check")
            return 0

        def fake_write() -> int:
            calls.append("write")
            return 0

        monkeypatch.setattr(generate_locales, "check", fake_check)
        monkeypatch.setattr(generate_locales, "write", fake_write)
        monkeypatch.setattr(sys, "argv", ["generate_locales.py", "--check"])
        assert generate_locales.main() == 0
        monkeypatch.setattr(sys, "argv", ["generate_locales.py"])
        assert generate_locales.main() == 0
        assert calls == ["check", "write"]
