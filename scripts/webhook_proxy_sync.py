#!/usr/bin/env python3
"""Transform engine for the webhook-proxy add-on promote / reset / dev-bump workflows.

The stable (``homeassistant-addon-webhook-proxy``) and dev
(``homeassistant-addon-webhook-proxy-dev``) flavors are a hand-maintained
duplicate: the same code with a fixed *identity* rewrite between them. This
module encodes that identity as two :class:`Flavor` profiles, each naming the
other as its sibling, and applies it mechanically:

* ``--direction promote``  copies dev -> stable (SRC=dev, DST=stable)
* ``--direction reset``    copies stable -> dev (SRC=stable, DST=dev)

``--direction bump`` copies nothing: it only raises the dev version
(``--bump dev`` for the next ``.devN``), and with ``--base-image-refresh`` adds
the release-notes entry for a Renovate base-image update.

Beyond the component code, the copy+rename set also spans every top-level
``*.py`` module (``start.py`` and its sibling modules; a destination module
the source no longer has is deleted), the ``Dockerfile``, ``config.yaml``, and
``translations/en.yaml`` — each may carry the ``mcp_proxy`` identity token (in
``translations/en.yaml`` it is the log-filter hint) that must flip with the
flavor.

Everything is expressed as small pure functions so the transform can be unit
tested without touching the filesystem. The one side-effecting step is
``ruff format`` on the emitted ``.py`` files, which re-wraps lines whose length
crossed the 88-column boundary purely because a token grew/shrank
(``mcp_proxy`` <-> ``mcp_proxy_dev``).

Round-trip invariant (the acceptance gate): because the two flavors already
differ only by this identity, ``reset`` on a clean tree must change nothing in
the dev dir except the ``version`` lines, and ``promote --bump patch`` must
change nothing in the stable dir except the ``version`` lines.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Flavor identity profiles (each one's sibling is the other)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Flavor:
    """The fixed, per-flavor identity of one webhook-proxy add-on variant."""

    addon_dir: str
    component: str
    slug: str
    config_name: str
    config_description: str
    boot: str
    stage: str | None
    mutex_notification_id: str
    # Not derivable from the other profile: no field there carries the short
    # label ("Webhook Proxy" / "Webhook Proxy (Dev)") start.py uses for it.
    sibling_label: str
    async_register_name: str
    dockerfile_hass_name: str
    dockerfile_hass_description: str
    manifest_name: str
    # The flavor-descriptor comment in start.py flips like the mutex constants:
    # "This is the {flavor_word} flavor: its sibling is the <sibling's
    # flavor_word, lowercased> add-on."
    flavor_word: str


STABLE = Flavor(
    addon_dir="homeassistant-addon-webhook-proxy",
    component="mcp_proxy",
    slug="ha_mcp_webhook_proxy",
    config_name="Nabu Casa - Webhook Proxy for HA MCP",
    config_description=(
        "Remote access proxy via Nabu Casa or any reverse proxy "
        "(Cloudflare, DuckDNS, nginx)"
    ),
    boot="auto",
    stage=None,
    mutex_notification_id="mcp_proxy_mutex",
    sibling_label="Webhook Proxy (Dev)",
    async_register_name="MCP Proxy",
    dockerfile_hass_name="Nabu Casa - Webhook Proxy for HA MCP",
    dockerfile_hass_description="Remote access proxy for HA MCP via webhook",
    manifest_name="MCP Webhook Proxy",
    flavor_word="STABLE",
)

DEV = Flavor(
    addon_dir="homeassistant-addon-webhook-proxy-dev",
    component="mcp_proxy_dev",
    slug="ha_mcp_webhook_proxy_dev",
    config_name="Nabu Casa - Webhook Proxy for HA MCP (Dev)",
    config_description=(
        "DEV CHANNEL (unstable) — remote access proxy via Nabu Casa or any "
        "reverse proxy. Cannot run alongside the stable Webhook Proxy app."
    ),
    boot="manual",
    stage="experimental",
    mutex_notification_id="mcp_proxy_dev_mutex",
    sibling_label="Webhook Proxy",
    async_register_name="MCP Proxy (Dev)",
    dockerfile_hass_name="Nabu Casa - Webhook Proxy for HA MCP (Dev)",
    dockerfile_hass_description="DEV channel — remote access proxy for HA MCP via webhook",
    manifest_name="MCP Webhook Proxy (Dev)",
    flavor_word="DEV",
)


# ---------------------------------------------------------------------------
# Version helpers (pure)
# ---------------------------------------------------------------------------
_STABLE_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_DEV_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.dev(\d+)$")


def parse_stable_version(version: str) -> tuple[int, int, int]:
    """Parse an ``X.Y.Z`` stable version into a ``(X, Y, Z)`` tuple."""
    m = _STABLE_RE.match(version.strip())
    if not m:
        raise ValueError(f"unparseable stable version: {version!r}")
    return int(m[1]), int(m[2]), int(m[3])


def parse_dev_version(version: str) -> tuple[tuple[int, int, int], int]:
    """Parse ``A.B.C.devN`` into ``((A, B, C), N)``."""
    m = _DEV_RE.match(version.strip())
    if not m:
        raise ValueError(f"unparseable dev version: {version!r}")
    return (int(m[1]), int(m[2]), int(m[3])), int(m[4])


def bump_stable(base: tuple[int, int, int], bump: str) -> tuple[int, int, int]:
    """Apply a semver bump to a ``(X, Y, Z)`` base tuple."""
    x, y, z = base
    if bump == "patch":
        return (x, y, z + 1)
    if bump == "minor":
        return (x, y + 1, 0)
    if bump == "major":
        return (x + 1, 0, 0)
    raise ValueError(f"unknown bump level: {bump!r}")


def promote_version(current_stable: str, bump: str) -> str:
    """Next stable version = current stable ``X.Y.Z`` bumped by ``bump``."""
    return "{}.{}.{}".format(*bump_stable(parse_stable_version(current_stable), bump))


def reset_version(current_dev: str, current_stable: str) -> str:
    """Next dev version, strictly increasing AND sorting ahead of stable.

    ``new_base = max(next_stable_patch, dev_base)``: the
    ``homeassistant-addon-webhook-proxy/AGENTS.md`` Versioning rule makes the
    dev base the NEXT stable patch (stable ``2.0.2`` → ``2.0.3.devN``)
    so dev always sorts ahead of the stable it will promote into — under
    PEP 440 a ``X.Y.Z.devN`` pre-release sorts BEHIND ``X.Y.Z``, so basing
    dev on stable's own base advertised the dev channel as older than the
    stable carrying the same code. A dev base already further ahead (an
    escalated line in progress) is kept. The ``devN`` counter restarts at 1
    on a base jump and advances by one otherwise, so the result strictly
    increases either way.
    """
    dev_base, dev_n = parse_dev_version(current_dev)
    stable_base = parse_stable_version(current_stable)
    next_patch = (stable_base[0], stable_base[1], stable_base[2] + 1)
    new_base = max(next_patch, dev_base)
    new_n = dev_n + 1 if new_base == dev_base else 1
    return "{}.{}.{}.dev{}".format(*new_base, new_n)


def next_dev_version(current_dev: str, bump: str) -> str:
    """``dev`` advances ``.devN``; other levels raise X.Y.Z and restart at ``.dev1``."""
    base, dev_n = parse_dev_version(current_dev)
    if bump == "dev":
        return "{}.{}.{}.dev{}".format(*base, dev_n + 1)
    return "{}.{}.{}.dev1".format(*bump_stable(base, bump))


BASE_IMAGE_REFRESH_NOTE = "- The Python base image moves to its latest digest."


def add_changelog_entry(text: str, version: str, date: str, note: str) -> str:
    """Insert a release entry above the newest one.

    Home Assistant shows an update's notes from the line that is exactly the
    new version down to the installed one, so the heading is the bare version.
    """
    newest = re.search(r"^## ", text, re.MULTILINE)
    if newest is None:
        raise ValueError("CHANGELOG.md has no release heading to insert above")
    entry = f"## {version}\n\n_Released {date}_\n\n{note}\n\n"
    return text[: newest.start()] + entry + text[newest.start() :]


# ---------------------------------------------------------------------------
# Text transforms (pure)
# ---------------------------------------------------------------------------
def rename_tokens(text: str, src_component: str, dst_component: str) -> str:
    """Blanket-rename the component token, e.g. ``mcp_proxy`` <-> ``mcp_proxy_dev``.

    When renaming the shorter token into the longer one (reset:
    ``mcp_proxy`` -> ``mcp_proxy_dev``), any literal that was already
    ``mcp_proxy_dev`` in the source (e.g. the sibling mutex id) becomes
    ``mcp_proxy_dev_dev``; a second pass collapses the doubled suffix back.
    """
    out = text.replace(src_component, dst_component)
    if dst_component.startswith(src_component) and dst_component != src_component:
        suffix = dst_component[len(src_component) :]  # e.g. "_dev"
        doubled = dst_component + suffix  # e.g. "mcp_proxy_dev_dev"
        while doubled in out:
            out = out.replace(doubled, dst_component)
    return out


def apply_start_py_identity(text: str, dst: Flavor) -> str:
    """Overwrite the flip-affected identity in start.py to the DST flavor.

    The four mutual-exclusion constants and the flavor-descriptor comment do
    NOT follow the blanket rename (the sibling relationship flips), so each is
    rewritten explicitly and robustly regardless of what the rename produced.
    The sibling's slug, mutex id and flavor word come from the other profile;
    ``SIBLING_LABEL`` comes from ``dst.sibling_label``.
    """
    sibling = DEV if dst is STABLE else STABLE
    for name, value in (
        ("SIBLING_SLUG_BASE", sibling.slug),
        ("MUTEX_NOTIFICATION_ID", dst.mutex_notification_id),
        ("SIBLING_MUTEX_NOTIFICATION_ID", sibling.mutex_notification_id),
        ("SIBLING_LABEL", dst.sibling_label),
    ):
        text = re.sub(rf'^{name} = "[^"]*"', f'{name} = "{value}"', text, flags=re.M)
    text = re.sub(
        r"# This is the \w+ flavor: its sibling is the \w+ add-on\.",
        f"# This is the {dst.flavor_word} flavor: its sibling is the "
        f"{sibling.flavor_word.lower()} add-on.",
        text,
    )
    return text


def apply_async_register_name(text: str, dst: Flavor) -> str:
    """Set the webhook display name (3rd positional arg to ``async_register``)."""
    return re.sub(
        r'(async_register\(\s*\n\s*hass,\s*\n\s*DOMAIN,\s*\n\s*)"[^"]*"',
        lambda m: m.group(1) + f'"{dst.async_register_name}"',
        text,
    )


def apply_dockerfile_labels(text: str, dst: Flavor) -> str:
    """Set the two ``io.hass.*`` labels (the COPY line is handled by rename)."""
    for label, value in (
        ("name", dst.dockerfile_hass_name),
        ("description", dst.dockerfile_hass_description),
    ):
        text = re.sub(rf'io\.hass\.{label}="[^"]*"', f'io.hass.{label}="{value}"', text)
    return text


# The one flavor-specific DOCS.md section, keyed by component. Everything else
# in DOCS.md is shared user documentation that the transform carries across
# (with the component token renamed); this block is each flavor's own identity
# wording and is swapped wholesale, like the start.py mutex constants.
# test_docs_banners_match_canonical keeps the committed files honest against
# these constants between syncs.
_DOCS_BANNER_RE = re.compile(r"^## Only one .*?(?=^## )", re.M | re.S)

DOCS_BANNERS = {
    "mcp_proxy": (
        "## Only one Webhook Proxy flavor runs at a time\n"
        "\n"
        "This add-on and its development counterpart, **Nabu Casa - Webhook Proxy for HA MCP\n"
        "(Dev)**, cannot run at the same time — they would collide over Home Assistant's root\n"
        "OAuth `/authorize` and `/token` routes. If you start this add-on while the **(Dev)**\n"
        "add-on is running, it refuses to start (a clear error in the add-on log plus a Home\n"
        "Assistant notification). Stop the (Dev) add-on first; the notification clears\n"
        "automatically on the next clean start.\n"
        "\n"
    ),
    "mcp_proxy_dev": (
        "## Only one flavor runs at a time (dev vs stable)\n"
        "\n"
        "This is the **dev** build. It is fully isolated from the stable Webhook Proxy app\n"
        "(separate integration, webhook URL, and OAuth credentials), but the two **cannot run at\n"
        "the same time** — they would collide over Home Assistant's root OAuth `/authorize` and\n"
        "`/token` routes. If you start this app while the stable **Webhook Proxy for HA MCP**\n"
        "app is running, it refuses to start (a clear error in the app log plus a Home\n"
        "Assistant notification). Stop the stable app first; the notification clears\n"
        "automatically on the next clean start.\n"
        "\n"
    ),
}


def transform_docs(src_text: str, src: Flavor, dst: Flavor) -> str:
    """Transform DOCS.md across flavors: token rename + flavor-banner swap.

    DOCS.md is shared user documentation; only the "Only one flavor runs at a
    time" section is flavor-specific, so after the component-token rename it
    is replaced with the destination's canonical block (DOCS_BANNERS).
    """
    renamed = rename_tokens(src_text, src.component, dst.component)
    # Lambda replacement: the banner is literal text, not a regex template.
    swapped, n = _DOCS_BANNER_RE.subn(lambda _m: DOCS_BANNERS[dst.component], renamed)
    if n != 1:
        raise ValueError(
            f"expected exactly one '## Only one …' banner section in "
            f"{src.addon_dir}/DOCS.md, found {n}"
        )
    return swapped


def apply_manifest(text: str, dst: Flavor, version: str) -> str:
    """Set ``domain``/``name``/``version`` in the component manifest.json."""
    values = {"domain": dst.component, "name": dst.manifest_name, "version": version}
    # Lambda replacement: the value is literal text, not a regex template.
    return re.sub(
        r'("(domain|name|version)":\s*")[^"]*(")',
        lambda m: m.group(1) + values[m.group(2)] + m.group(3),
        text,
    )


def transform_config_yaml(src_text: str, dst: Flavor, version: str) -> str:
    """Rebuild config.yaml from the SRC flavor's file, DST identity + version.

    Every non-identity key (arch/init/startup/hassio_*/host_network/map/
    options/schema/url) is preserved verbatim; only name/description/version/
    slug/boot/stage are set. ``stage: experimental`` is inserted right after
    ``url:`` for dev and removed for stable, matching the two files' layout.
    """
    lines = src_text.split("\n")

    def set_scalar(key: str, value: str, *, quote: bool = True) -> None:
        rendered = f'"{value}"' if quote else value
        for i, line in enumerate(lines):
            if re.match(rf"^{re.escape(key)}:(\s|$)", line):
                lines[i] = f"{key}: {rendered}"
                return
        raise ValueError(f"top-level key {key!r} not found in config.yaml")

    set_scalar("name", dst.config_name)
    set_scalar("description", dst.config_description)
    set_scalar("version", version)
    set_scalar("slug", dst.slug)
    set_scalar("boot", dst.boot, quote=False)

    stage_idx = next(
        (i for i, ln in enumerate(lines) if re.match(r"^stage:(\s|$)", ln)), None
    )
    if dst.stage is None:
        if stage_idx is not None:
            del lines[stage_idx]
    elif stage_idx is not None:
        lines[stage_idx] = f"stage: {dst.stage}"
    else:
        url_idx = next(
            (i for i, ln in enumerate(lines) if re.match(r"^url:(\s|$)", ln)), None
        )
        insert_at = url_idx + 1 if url_idx is not None else len(lines)
        lines.insert(insert_at, f"stage: {dst.stage}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Orchestration (filesystem I/O)
# ---------------------------------------------------------------------------
def _read_config_version(path: Path) -> str:
    m = re.search(r'^version:\s*"([^"]+)"', path.read_text(encoding="utf-8"), re.M)
    if not m:
        raise ValueError(f"no version line in {path}")
    return m.group(1)


def _ruff_format(paths: list[Path], root: Path) -> None:
    """Run ``ruff format`` so token-length-driven line wrapping matches."""
    ruff = shutil.which("ruff")
    if ruff is None:
        raise RuntimeError(
            "ruff not found on PATH; it is required to normalize formatting "
            "after the token rename"
        )
    subprocess.run(
        [ruff, "format", *[str(p) for p in paths]],
        check=True,
        cwd=str(root),
        stdout=subprocess.DEVNULL,
    )


def _edit(path: Path, transform: Callable[[str], str]) -> None:
    path.write_text(transform(path.read_text(encoding="utf-8")), encoding="utf-8")


def rebase_dev_version(new_stable: str, root: Path = REPO_ROOT) -> str:
    """Rewrite the dev flavor's version files onto ``new_stable``'s line.

    Called by the promote transform so the promote PR itself carries the dev
    version rebase (next stable patch + ``.dev1`` — see ``reset_version``)
    instead of a follow-up reset PR existing only for the version line. Only
    the two version-bearing files are touched; the dev code is left alone
    (right after a promote it is identical to stable anyway). Reuses the
    identity writers, which are idempotent on the dev tree's own identity.
    """
    dev_dir = root / DEV.addon_dir
    new_dev = reset_version(_read_config_version(dev_dir / "config.yaml"), new_stable)
    _edit(dev_dir / "config.yaml", lambda t: transform_config_yaml(t, DEV, new_dev))
    _edit(
        dev_dir / DEV.component / "manifest.json",
        lambda t: apply_manifest(t, DEV, new_dev),
    )
    return new_dev


def bump_dev_version(
    bump: str, changelog_date: str | None = None, root: Path = REPO_ROOT
) -> str:
    """Raise the dev flavor's version in config.yaml and manifest.json.

    The dev version guard fails any change to the dev app without a higher
    version. With ``changelog_date``, also add the base-image release entry:
    Renovate runs this when it moves the dev app's Python base digest.
    """
    dev_dir = root / DEV.addon_dir
    config = dev_dir / "config.yaml"
    manifest = dev_dir / DEV.component / "manifest.json"
    changelog = dev_dir / "CHANGELOG.md"
    new_dev = next_dev_version(_read_config_version(config), bump)
    # Everything is computed before anything is written, so a failure leaves
    # no half-bumped tree for Renovate to commit.
    edits = {
        config: transform_config_yaml(config.read_text(encoding="utf-8"), DEV, new_dev),
        manifest: apply_manifest(manifest.read_text(encoding="utf-8"), DEV, new_dev),
    }
    if json.loads(edits[manifest]).get("version") != new_dev:
        raise ValueError(f"{manifest} has no version field to set")
    if changelog_date is not None:
        edits[changelog] = add_changelog_entry(
            changelog.read_text(encoding="utf-8"),
            new_dev,
            changelog_date,
            BASE_IMAGE_REFRESH_NOTE,
        )
    for path, text in edits.items():
        path.write_text(text, encoding="utf-8")
    return new_dev


def sync(direction: str, bump: str | None = None, root: Path = REPO_ROOT) -> str:
    """Apply the promote/reset transform in place. Returns the new version."""
    if direction == "promote":
        src, dst = DEV, STABLE
        if bump is None:
            raise ValueError("--bump is required for --direction promote")
        version = promote_version(
            _read_config_version(root / STABLE.addon_dir / "config.yaml"), bump
        )
    elif direction == "reset":
        src, dst = STABLE, DEV
        version = reset_version(
            _read_config_version(root / DEV.addon_dir / "config.yaml"),
            _read_config_version(root / STABLE.addon_dir / "config.yaml"),
        )
    else:
        raise ValueError(f"unknown direction: {direction!r}")

    src_dir = root / src.addon_dir
    dst_dir = root / dst.addon_dir
    dst_comp = dst_dir / dst.component

    # 1. Replace the component dir + the top-level modules (start.py and its
    # siblings), and copy the Dockerfile / translations.
    if dst_comp.exists():
        shutil.rmtree(dst_comp)
    shutil.copytree(
        src_dir / src.component,
        dst_comp,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    src_modules = {p.name for p in src_dir.glob("*.py")}
    for stale in dst_dir.glob("*.py"):
        if stale.name not in src_modules:
            stale.unlink()
    modules = [dst_dir / name for name in sorted(src_modules)]
    for module in modules:
        shutil.copy2(src_dir / module.name, module)
    shutil.copy2(src_dir / "Dockerfile", dst_dir / "Dockerfile")
    shutil.copy2(
        src_dir / "translations" / "en.yaml", dst_dir / "translations" / "en.yaml"
    )

    # DOCS.md joins the transform: shared content is carried across (token-
    # renamed) and the flavor-specific banner section is swapped to the
    # destination's canonical wording — no manual carry-over pass.
    docs_src = (src_dir / "DOCS.md").read_text(encoding="utf-8")
    (dst_dir / "DOCS.md").write_text(
        transform_docs(docs_src, src, dst), encoding="utf-8"
    )

    # 2. Blanket token rename on the copied code + Dockerfile + translations.
    rename_targets = [
        *modules,
        dst_dir / "Dockerfile",
        dst_dir / "translations" / "en.yaml",
    ]
    rename_targets += [
        p
        for p in sorted(dst_comp.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    ]
    for path in rename_targets:
        _edit(path, lambda t: rename_tokens(t, src.component, dst.component))

    # 3. Overwrite the flip-affected identity in start.py.
    start_py = dst_dir / "start.py"
    _edit(start_py, lambda t: apply_start_py_identity(t, dst))

    # 4. Overwrite the async_register display name.
    _edit(dst_comp / "__init__.py", lambda t: apply_async_register_name(t, dst))

    # 5. Rebuild config.yaml from SRC + DST identity + version.
    config_yaml = dst_dir / "config.yaml"
    config_yaml.write_text(
        transform_config_yaml(
            (src_dir / "config.yaml").read_text(encoding="utf-8"), dst, version
        ),
        encoding="utf-8",
    )

    # 6. Set the Dockerfile labels.
    _edit(dst_dir / "Dockerfile", lambda t: apply_dockerfile_labels(t, dst))

    # 7. Set manifest domain/name/version.
    _edit(dst_comp / "manifest.json", lambda t: apply_manifest(t, dst, version))

    # Re-wrap .py lines whose length crossed 88 cols due to the token swap.
    _ruff_format([*modules, *sorted(dst_comp.rglob("*.py"))], root)

    if direction == "promote":
        # The promote PR itself carries the dev version-line rebase — see
        # rebase_dev_version. Stdout stays the stable version (the promote
        # workflow captures it); the dev version is visible in the diff.
        rebase_dev_version(version, root)

    return version


def _release_date(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    now: datetime.datetime | None,
) -> str | None:
    """The changelog entry's date with ``--base-image-refresh``, else None."""
    if args.direction != "bump" and (args.base_image_refresh or args.date):
        parser.error("--base-image-refresh and --date apply to --direction bump only")
    if not args.base_image_refresh:
        if args.date is not None:
            parser.error("--date applies only with --base-image-refresh")
        return None
    date: str | None = args.date
    if date is None:
        return (now or datetime.datetime.now(datetime.UTC)).date().isoformat()
    return date


def _iso_date(value: str) -> str:
    """argparse type for ``--date``: refuses anything but an ISO date."""
    return datetime.date.fromisoformat(value).isoformat()


def main(argv: list[str] | None = None, now: datetime.datetime | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Promote (dev -> stable) or reset (stable -> dev) the "
        "webhook-proxy add-on in place, or bump the dev version."
    )
    parser.add_argument(
        "--direction", required=True, choices=["promote", "reset", "bump"]
    )
    parser.add_argument(
        "--bump",
        choices=["dev", "patch", "minor", "major"],
        help="required for promote (not dev) and bump; ignored for reset",
    )
    parser.add_argument(
        "--base-image-refresh",
        action="store_true",
        help="bump only: add the base-image release entry to the dev changelog",
    )
    parser.add_argument(
        "--date",
        type=_iso_date,
        help="with --base-image-refresh: the release date (YYYY-MM-DD, "
        "default today in UTC)",
    )
    args = parser.parse_args(argv)

    if args.direction in ("promote", "bump") and args.bump is None:
        parser.error(f"--bump is required for --direction {args.direction}")
    if args.direction == "promote" and args.bump == "dev":
        parser.error("--bump dev applies to --direction bump only")
    date = _release_date(parser, args, now)

    if args.direction == "bump":
        new_version = bump_dev_version(args.bump, date, root=REPO_ROOT)
    else:
        new_version = sync(args.direction, args.bump, root=REPO_ROOT)
    print(new_version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
