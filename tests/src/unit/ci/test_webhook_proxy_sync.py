"""Unit tests for the webhook-proxy promote/reset transform engine.

Most tests exercise the pure string transforms of ``scripts/webhook_proxy_sync.py``:
the semver bump math, the monotonic dev-reset rule (including the case where
stable's base is *behind* dev's) and the per-file transforms.

The dev version rewrite runs on files the test writes under ``tmp_path``. The
round-trip tests (``reset``/``promote`` of a copy of one committed add-on tree
reproduces the other) run only at sync points; see the note on
``_sync_point_only`` below.
"""

import datetime
import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SYNC_PATH = REPO_ROOT / "scripts" / "webhook_proxy_sync.py"

# The committed-tree drift guards below are SYNC-POINT invariants, not
# development-time invariants: PRs land on the DEV flavor only (the stable
# guard blocks direct stable edits), so dev intentionally runs AHEAD of stable
# between promotes, and the two committed trees are only supposed to be
# identity-equal right after the promote/reset transform has run. Those
# workflows set WEBHOOK_PROXY_TREES_SYNCED=1 and run this file as the
# transform's acceptance gate; in regular per-PR CI the drift guards skip
# (every pure transform-engine test above them still runs everywhere).
_sync_point_only = pytest.mark.skipif(
    os.environ.get("WEBHOOK_PROXY_TREES_SYNCED") != "1",
    reason="committed-tree drift guards apply only at promote/reset sync "
    "points (WEBHOOK_PROXY_TREES_SYNCED=1); the dev flavor intentionally "
    "runs ahead of stable between promotes",
)


def _load_sync():
    spec = importlib.util.spec_from_file_location("webhook_proxy_sync", SYNC_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # Register before exec so the module's @dataclass can resolve its own
    # __module__ (dataclasses looks it up in sys.modules during processing).
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)  # safe: module-level has no side effects
    return mod


sync = _load_sync()


def _version_key(version: str) -> tuple[int, int, int, float]:
    """Sortable key matching the dev version-guard's ordering."""
    (major, minor, patch), dev_n = (
        (sync.parse_dev_version(version))
        if ".dev" in version
        else (sync.parse_stable_version(version), float("inf"))
    )
    return (major, minor, patch, dev_n)


# ---------------------------------------------------------------------------
# Promote: semver bump math
# ---------------------------------------------------------------------------
def test_promote_bump_patch():
    assert sync.promote_version("1.2.3", "patch") == "1.2.4"
    assert sync.promote_version("1.2.9", "patch") == "1.2.10"
    assert sync.promote_version("0.0.0", "patch") == "0.0.1"


def test_promote_bump_minor():
    assert sync.promote_version("1.2.3", "minor") == "1.3.0"
    assert sync.promote_version("1.0.9", "minor") == "1.1.0"


def test_promote_bump_major():
    assert sync.promote_version("1.2.3", "major") == "2.0.0"
    assert sync.promote_version("9.9.9", "major") == "10.0.0"


def test_bump_stable_tuple_math():
    assert sync.bump_stable((1, 2, 3), "patch") == (1, 2, 4)
    assert sync.bump_stable((1, 2, 3), "minor") == (1, 3, 0)
    assert sync.bump_stable((1, 2, 3), "major") == (2, 0, 0)


# ---------------------------------------------------------------------------
# Reset: dev version must ALWAYS strictly increase
# ---------------------------------------------------------------------------
def test_reset_moves_to_next_stable_patch_with_fresh_counter():
    # homeassistant-addon-webhook-proxy/AGENTS.md § Versioning: the dev base is
    # the NEXT stable patch, so the dev channel
    # sorts AHEAD of the stable it will promote into (PEP 440 puts
    # 1.2.3.devN BEHIND 1.2.3). Counter restarts on the base jump.
    assert sync.reset_version("1.2.3.dev1", "1.2.3") == "1.2.4.dev1"


def test_reset_takes_next_patch_above_stable_when_stable_is_ahead():
    # stable ahead of dev's base -> base climbs past it, counter restarts
    assert sync.reset_version("1.0.0.dev3", "1.5.0") == "1.5.1.dev1"


def test_reset_advances_counter_when_dev_base_already_next_patch():
    # dev already sits on the next stable patch -> same base, counter advances
    assert sync.reset_version("1.2.4.dev2", "1.2.3") == "1.2.4.dev3"


def test_reset_still_increases_when_stable_base_is_behind_dev():
    # The key case: stable's code is BEHIND dev's base. The version must still
    # strictly increase (max-base keeps the higher base; devN advances).
    new = sync.reset_version("2.0.0.dev5", "1.5.0")
    assert new == "2.0.0.dev6"
    assert _version_key(new) > _version_key("2.0.0.dev5")
    # base must not regress to stable's lower (1.5.0) base
    assert new.startswith("2.0.0.")


def test_reset_monotonic_across_a_range_of_pairs():
    pairs = [
        ("1.2.3.dev1", "1.2.3"),
        ("1.0.0.dev9", "1.5.0"),
        ("2.0.0.dev5", "1.5.0"),
        ("1.2.9.dev2", "1.2.3"),
        ("3.4.5.dev1", "3.4.5"),
        ("0.1.0.dev1", "0.0.9"),
    ]
    for current_dev, current_stable in pairs:
        new = sync.reset_version(current_dev, current_stable)
        assert _version_key(new) > _version_key(current_dev), (
            f"reset({current_dev}, {current_stable}) = {new} did not increase"
        )
        # The doc invariant the old max-base rule silently violated: the new
        # dev version must sort AHEAD of the stable it will promote into
        # (_version_key models PEP 440's devN-before-release ordering).
        assert _version_key(new) > _version_key(current_stable), (
            f"reset({current_dev}, {current_stable}) = {new} sorts behind stable"
        )


def test_rebase_dev_version_writes_both_files_in_place(tmp_path):
    """The promote transform's in-PR dev version rebase: only the two
    version-bearing dev files change, onto the next-stable-patch line."""
    stable_cfg = (
        'name: "x"\ndescription: "y"\nversion: "2.1.0"\n'
        'slug: "s"\nurl: "u"\narch:\n  - amd64\nboot: auto\n'
    )
    dev_dir = tmp_path / sync.DEV.addon_dir
    (dev_dir / sync.DEV.component).mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        sync.transform_config_yaml(stable_cfg, sync.DEV, "2.0.5.dev3"),
        encoding="utf-8",
    )
    manifest = dev_dir / sync.DEV.component / "manifest.json"
    manifest.write_text(
        '{\n  "domain": "mcp_proxy_dev",\n  "name": "n",\n'
        '  "version": "2.0.5.dev3"\n}\n',
        encoding="utf-8",
    )

    new_dev = sync.rebase_dev_version("2.1.0", root=tmp_path)

    assert new_dev == "2.1.1.dev1"
    cfg_text = (dev_dir / "config.yaml").read_text(encoding="utf-8")
    assert 'version: "2.1.1.dev1"' in cfg_text
    # Idempotent identity rewrite: still exactly one stage line, dev-shaped.
    assert cfg_text.split("\n").count("stage: experimental") == 1
    assert '"version": "2.1.1.dev1"' in manifest.read_text(encoding="utf-8")
    assert _version_key(new_dev) > _version_key("2.1.0")


@pytest.mark.parametrize(
    ("bump", "expected"),
    [
        # The next build on the same base: only .devN advances.
        ("dev", "3.0.7.dev3"),
        # A level bump moves the base (bump_stable) and restarts at .dev1.
        ("patch", "3.0.8.dev1"),
    ],
)
def test_dev_bump_gives_a_version_the_dev_guard_accepts(bump, expected):
    """The dev version guard fails a dev app change whose version does not
    increase or is not ``X.Y.Z.devN``."""
    new = sync.next_dev_version("3.0.7.dev2", bump)

    assert new == expected
    assert _version_key(new) > _version_key("3.0.7.dev2")


@pytest.mark.parametrize(
    "argv",
    [
        ["--direction", "reset", "--base-image-refresh"],
        ["--direction", "bump", "--bump", "dev", "--date", "2026-01-15"],
        [
            "--direction",
            "bump",
            "--bump",
            "dev",
            "--base-image-refresh",
            "--date",
            "15/01/2026",
        ],
    ],
)
def test_a_release_date_option_that_would_be_ignored_is_refused(
    argv, tmp_path, monkeypatch
):
    """An option the run would silently drop, or a date that is not one,
    must stop the run instead of writing a changelog without it."""
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)

    with pytest.raises(SystemExit) as exc:
        sync.main(argv)

    assert exc.value.code == 2


def test_renovate_dev_proxy_base_update_bumps_the_version_with_release_notes(
    tmp_path, monkeypatch
):
    """Renovate's dev proxy base update would fail the dev version guard
    without a bump, and Home Assistant shows the whole changelog for an update
    whose version has no heading."""
    rule = next(
        rule
        for rule in json.loads((REPO_ROOT / "renovate.json").read_text())[
            "packageRules"
        ]
        if rule.get("matchFileNames") == [f"{sync.DEV.addon_dir}/Dockerfile"]
    )
    (command,) = rule["postUpgradeTasks"]["commands"]
    argv = command.split()
    argv = argv[argv.index("scripts/webhook_proxy_sync.py") + 1 :]

    src = REPO_ROOT / sync.DEV.addon_dir
    dev_dir = tmp_path / sync.DEV.addon_dir
    (dev_dir / sync.DEV.component).mkdir(parents=True)
    manifest = f"{sync.DEV.component}/manifest.json"
    for rel in ("config.yaml", manifest, "CHANGELOG.md"):
        shutil.copy(src / rel, dev_dir / rel)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    old = json.loads((src / manifest).read_text(encoding="utf-8"))["version"]
    old_changelog = (src / "CHANGELOG.md").read_text(encoding="utf-8")
    monkeypatch.setattr(sync, "REPO_ROOT", tmp_path)

    # Renovate passes no --date: the entry takes the run's UTC date.
    now = datetime.datetime(2026, 1, 15, 23, 30, tzinfo=datetime.UTC)
    assert sync.main(argv, now=now) == 0

    # Renovate commits only the files its fileFilters name.
    written = {
        p.relative_to(tmp_path).as_posix()
        for p in tmp_path.rglob("*")
        if p.is_file() and before.get(p) != p.read_bytes()
    }
    assert written <= set(rule["postUpgradeTasks"]["fileFilters"])
    new = json.loads((dev_dir / manifest).read_text(encoding="utf-8"))["version"]
    assert f'version: "{new}"' in (dev_dir / "config.yaml").read_text(encoding="utf-8")
    assert _version_key(new) > _version_key(old)
    changelog = (dev_dir / "CHANGELOG.md").read_text(encoding="utf-8")
    headings = [line for line in changelog.splitlines() if line.startswith("## ")]
    assert headings[0] == f"## {new}"
    assert f"## {new}\n\n_Released 2026-01-15_\n" in changelog
    previous = old_changelog[old_changelog.index("\n## ") :]
    assert changelog.endswith(previous)


# ---------------------------------------------------------------------------
# The STABLE and DEV identity profiles
# ---------------------------------------------------------------------------
def test_dev_component_is_the_stable_component_with_a_dev_suffix():
    assert sync.DEV.component == sync.STABLE.component + "_dev"


_START_PY_IDENTITY = (
    "# This is the {word} flavor: its sibling is the {sibling_word} add-on.\n"
    'SIBLING_SLUG_BASE = "{slug}"\n'
    'MUTEX_NOTIFICATION_ID = "{mutex}"\n'
    'SIBLING_MUTEX_NOTIFICATION_ID = "{sibling_mutex}"\n'
    'SIBLING_LABEL = "{label}"\n'
)


# Expected values are the ones the committed start.py of each flavor carries.
@pytest.mark.parametrize(
    ("dst", "expected"),
    [
        (
            sync.DEV,
            {
                "word": "DEV",
                "sibling_word": "stable",
                "slug": "ha_mcp_webhook_proxy",
                "mutex": "mcp_proxy_dev_mutex",
                "sibling_mutex": "mcp_proxy_mutex",
                "label": "Webhook Proxy",
            },
        ),
        (
            sync.STABLE,
            {
                "word": "STABLE",
                "sibling_word": "dev",
                "slug": "ha_mcp_webhook_proxy_dev",
                "mutex": "mcp_proxy_mutex",
                "sibling_mutex": "mcp_proxy_dev_mutex",
                "label": "Webhook Proxy (Dev)",
            },
        ),
    ],
    ids=["DEV", "STABLE"],
)
def test_start_py_identity_names_the_other_flavor_as_sibling(dst, expected):
    source = _START_PY_IDENTITY.format(
        word="X", sibling_word="y", slug="", mutex="", sibling_mutex="", label=""
    )
    flipped = sync.apply_start_py_identity(source, dst)
    assert flipped == _START_PY_IDENTITY.format(**expected)


@pytest.mark.parametrize("dst", [sync.DEV, sync.STABLE], ids=["DEV", "STABLE"])
def test_dockerfile_labels_take_the_flavor_values(dst):
    labels = sync.apply_dockerfile_labels(
        'io.hass.name="x"\nio.hass.description="y"\n', dst
    )
    assert labels == (
        f'io.hass.name="{dst.dockerfile_hass_name}"\n'
        f'io.hass.description="{dst.dockerfile_hass_description}"\n'
    )


@pytest.mark.parametrize("dst", [sync.DEV, sync.STABLE], ids=["DEV", "STABLE"])
def test_manifest_takes_the_flavor_identity_and_the_version(dst):
    manifest = '{"domain": "a", "name": "b", "version": "0", "iot_class": "c"}'
    assert json.loads(sync.apply_manifest(manifest, dst, "9.9.9")) == {
        "domain": dst.component,
        "name": dst.manifest_name,
        "version": "9.9.9",
        "iot_class": "c",
    }


# ---------------------------------------------------------------------------
# Spot-checks on the pure text transforms (round-trip inverse behavior)
# ---------------------------------------------------------------------------
def test_rename_tokens_reset_collapses_doubled_suffix():
    # reset direction: mcp_proxy -> mcp_proxy_dev, with a pre-existing
    # mcp_proxy_dev literal that must not become mcp_proxy_dev_dev.
    src = 'A = "mcp_proxy_mutex"\nB = "mcp_proxy_dev_mutex"\n'
    out = sync.rename_tokens(src, "mcp_proxy", "mcp_proxy_dev")
    assert out == 'A = "mcp_proxy_dev_mutex"\nB = "mcp_proxy_dev_mutex"\n'
    assert "mcp_proxy_dev_dev" not in out


def test_rename_tokens_promote_is_plain_substitution():
    src = 'x = "/opt/mcp_proxy_dev"\ny = "mcp_proxy_mutex"\n'
    out = sync.rename_tokens(src, "mcp_proxy_dev", "mcp_proxy")
    assert out == 'x = "/opt/mcp_proxy"\ny = "mcp_proxy_mutex"\n'


def test_config_yaml_stage_added_for_dev_removed_for_stable():
    stable_cfg = (
        'name: "x"\ndescription: "y"\nversion: "1.2.3"\n'
        'slug: "s"\nurl: "u"\narch:\n  - amd64\nboot: auto\n'
    )
    dev_out = sync.transform_config_yaml(stable_cfg, sync.DEV, "1.2.3.dev2")
    lines = dev_out.split("\n")
    assert 'slug: "ha_mcp_webhook_proxy_dev"' in lines
    assert "boot: manual" in lines
    assert "stage: experimental" in lines
    # stage sits directly after the url line, matching the dev layout
    assert lines[lines.index("stage: experimental") - 1].startswith("url:")

    # promoting that dev config back to stable drops the stage line
    stable_out = sync.transform_config_yaml(dev_out, sync.STABLE, "1.2.4")
    assert "stage: experimental" not in stable_out.split("\n")
    assert "boot: auto" in stable_out.split("\n")


# Files that legitimately differ between the two hand-maintained flavors and are
# NOT part of the identity transform, so the drift guards below compare them
# against neither flavor's transform output. Hand-maintained allowlist — every
# code / identity file (the component dir, start.py, Dockerfile, config.yaml,
# manifest.json, translations/en.yaml, DOCS.md) IS transformed and MUST NOT
# appear here; a real identity-token miss must be reconciled, not hidden by
# padding this set. Only contributor docs live here:
#   * AGENTS.md    — maintainer notes; the full doc lives in the stable tree,
#                    the dev tree carries a hand-written pointer stub to it
#   * CLAUDE.md    — per-flavor symlink alias of that flavor's AGENTS.md
#   * CHANGELOG.md — release-pipeline-synced per flavor, independent content
# DOCS.md left this list when it joined the transform (token rename + flavor
# banner swap, see transform_docs) — the drift guards now cover it too.
_DRIFT_ALLOWLIST = frozenset({"AGENTS.md", "CLAUDE.md", "CHANGELOG.md"})


# ---------------------------------------------------------------------------
# DOCS.md transform
# ---------------------------------------------------------------------------


def _docs_text(flavor) -> str:
    return (REPO_ROOT / flavor.addon_dir / "DOCS.md").read_text(encoding="utf-8")


def test_docs_banners_match_canonical():
    """Each committed DOCS.md must carry its flavor's canonical banner.

    The banner is identity, owned by DOCS_BANNERS in the sync script (like the
    start.py mutex constants). A hand edit to a committed banner without
    updating the constant would be silently reverted at the next promote/reset
    — fail immediately instead. This checks presence only; the transform tests
    below fail when a DOCS.md carries the banner other than once
    (``transform_docs`` refuses any other count).
    """
    for flavor in (sync.STABLE, sync.DEV):
        text = _docs_text(flavor)
        banner = sync.DOCS_BANNERS[flavor.component]
        assert banner in text, (
            f"{flavor.addon_dir}/DOCS.md banner diverged from "
            "DOCS_BANNERS in scripts/webhook_proxy_sync.py — edit them together"
        )


def test_transform_docs_promote_direction():
    out = sync.transform_docs(_docs_text(sync.DEV), sync.DEV, sync.STABLE)
    assert sync.DOCS_BANNERS["mcp_proxy"] in out
    assert "This is the **dev** build" not in out
    assert "mcp_proxy_dev" not in out


def test_transform_docs_reset_direction():
    out = sync.transform_docs(_docs_text(sync.STABLE), sync.STABLE, sync.DEV)
    assert sync.DOCS_BANNERS["mcp_proxy_dev"] in out
    assert "This is the **dev** build" in out


def test_transform_docs_round_trips():
    dev = _docs_text(sync.DEV)
    there = sync.transform_docs(dev, sync.DEV, sync.STABLE)
    back = sync.transform_docs(there, sync.STABLE, sync.DEV)
    assert back == dev


def test_transform_docs_requires_exactly_one_banner():
    with pytest.raises(ValueError, match="exactly one"):
        sync.transform_docs("# No banner here\n", sync.DEV, sync.STABLE)


def _assert_committed_equals_transform(tmp_path, direction, src, dst, bump=None):
    """Seed the produced tree from the SOURCE flavor, run the identity
    transform, and assert the result equals the committed DESTINATION tree for
    every file except the hand-maintained doc allowlist (version lines
    normalized).

    Seeding the produced (destination) tree from the committed SOURCE — not the
    destination — is the crux of the guard: any file the transform SHOULD emit
    but doesn't touch then remains the untransformed source verbatim and
    mismatches the committed destination, surfacing an identity file left out of
    the transform (as ``translations/en.yaml`` once was). Seeding from the
    destination would compare such a file to itself and hide the drift.
    """
    src_committed = REPO_ROOT / src.addon_dir
    dst_committed = REPO_ROOT / dst.addon_dir

    # Stage the committed SOURCE tree twice — as the transform's input (src dir)
    # AND as the produced tree's seed (dst dir) — plus the ruff config, in a
    # scratch root; never touches the real worktree.
    shutil.copytree(
        src_committed,
        tmp_path / src.addon_dir,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(
        src_committed,
        tmp_path / dst.addon_dir,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    # The component dir is RENAMED (mcp_proxy <-> mcp_proxy_dev) and rebuilt
    # wholesale by the transform, so the source-named copy the seed left in the
    # destination dir is a pure seeding artifact — drop it so the transform
    # produces the destination component dir cleanly. Its files are still fully
    # compared, under the destination name.
    shutil.rmtree(tmp_path / dst.addon_dir / src.component)
    # config.yaml IS transformed (rebuilt from the source), but sync() first
    # reads the DESTINATION's current version out of it, and that version must
    # parse in the destination's format (dev ``X.Y.Z.devN`` vs stable
    # ``X.Y.Z``). Restore the committed destination config.yaml solely so that
    # read succeeds; the transform overwrites it and the comparison version-
    # normalizes it, so this hides nothing.
    shutil.copy2(
        dst_committed / "config.yaml", tmp_path / dst.addon_dir / "config.yaml"
    )
    shutil.copy2(REPO_ROOT / "pyproject.toml", tmp_path / "pyproject.toml")

    sync.sync(direction, bump=bump, root=tmp_path)

    produced = tmp_path / dst.addon_dir
    ver_re = re.compile(r'("?version"?:\s*")[^"]+(")')

    def norm(path: Path) -> str:
        text = path.read_text(encoding="utf-8")
        if path.name in ("config.yaml", "manifest.json"):
            text = ver_re.sub(r"\1<VERSION>\2", text)
        return text

    def files(root: Path) -> dict:
        return {
            p.relative_to(root): p
            for p in root.rglob("*")
            if p.is_file()
            and "__pycache__" not in p.parts
            and p.name not in _DRIFT_ALLOWLIST
        }

    committed_files = files(dst_committed)
    produced_files = files(produced)
    assert set(committed_files) == set(produced_files), (
        f"{dst.addon_dir} file set differs from transform({src.addon_dir}) "
        f"(allowlist {sorted(_DRIFT_ALLOWLIST)} excluded): "
        f"{set(committed_files) ^ set(produced_files)}"
    )
    drifted = [
        str(rel)
        for rel in sorted(committed_files)
        if norm(committed_files[rel]) != norm(produced_files[rel])
    ]
    assert not drifted, (
        f"committed {dst.addon_dir} tree has drifted from "
        f"transform({src.addon_dir}) — regenerate it with "
        f"scripts/webhook_proxy_sync.py: {drifted}"
    )


def _stage_both_trees(root: Path) -> None:
    """Copy both committed app trees and the ruff config under ``root``."""
    import shutil

    for flavor in (sync.STABLE, sync.DEV):
        shutil.copytree(
            REPO_ROOT / flavor.addon_dir,
            root / flavor.addon_dir,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    shutil.copy2(REPO_ROOT / "pyproject.toml", root / "pyproject.toml")


def test_promote_carries_a_sibling_module_with_its_tokens_renamed(tmp_path):
    """start.py imports its sibling modules from the image root; a promote
    that left one behind would ship a stable app that cannot start."""
    _stage_both_trees(tmp_path)
    (tmp_path / sync.DEV.addon_dir / "extra_module.py").write_text(
        'STATE = "/config/.mcp_proxy_dev_state.json"\n', encoding="utf-8"
    )

    sync.sync("promote", bump="patch", root=tmp_path)

    carried = tmp_path / sync.STABLE.addon_dir / "extra_module.py"
    assert carried.read_text(encoding="utf-8") == (
        'STATE = "/config/.mcp_proxy_state.json"\n'
    )


def test_promote_removes_a_module_the_source_no_longer_has(tmp_path):
    """A module dev deleted must not linger in stable, where nothing keeps it
    in step with the code that replaced it."""
    _stage_both_trees(tmp_path)
    stale = tmp_path / sync.STABLE.addon_dir / "retired_module.py"
    stale.write_text("RETIRED = True\n", encoding="utf-8")

    sync.sync("promote", bump="patch", root=tmp_path)

    assert not stale.exists()


@_sync_point_only
def test_committed_dev_equals_reset_transform_of_stable(tmp_path):
    """Sync-point drift guard: the committed dev tree MUST equal reset(stable) — the
    identity transform applied to the committed stable tree — modulo the version
    lines and the hand-maintained doc allowlist. Any silent divergence between
    the two hand-maintained copies (a stable fix not mirrored into dev, or an
    identity file left out of the transform) fails CI here. Strictly stronger
    than the token-only contamination test: the produced tree is seeded from the
    SOURCE (stable) flavor, so a file the transform forgets to emit surfaces as
    the untransformed source verbatim instead of comparing equal to itself.
    """
    _assert_committed_equals_transform(tmp_path, "reset", sync.STABLE, sync.DEV)


@_sync_point_only
def test_committed_stable_equals_promote_transform_of_dev(tmp_path):
    """Sync-point reverse drift guard: the committed stable tree MUST equal promote(dev) —
    the inverse identity transform applied to the committed dev tree — modulo
    the version lines and the hand-maintained doc allowlist. Mirrors the reset
    drift guard for the promote direction, confirming the reverse transform
    restores the stable mutex constants, drops `stage:`, and applies the stable
    identity/labels. A dev-only change not mirrored back into stable (or a broken
    inverse) fails CI here. Seeded from the SOURCE (dev) flavor so a dropped
    identity file surfaces rather than comparing equal to itself.
    """
    _assert_committed_equals_transform(
        tmp_path, "promote", sync.DEV, sync.STABLE, bump="patch"
    )
