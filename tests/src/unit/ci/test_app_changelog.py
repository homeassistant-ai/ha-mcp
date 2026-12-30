"""The stable app's changelog, as the release workflow writes it, lets Home
Assistant cut an app update's release notes to the pending versions (#3301).

Core's own ``hassio`` integration reads the changelog from the stand-in
Supervisor (``_hassio_updates_core``); the root ``CHANGELOG.md`` is the input.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from homeassistant.components.hassio.const import ADDONS_COORDINATOR
from homeassistant.components.hassio.entity import HassioAddonEntity
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient

from .._hassio_core import install_apps
from .._hassio_updates_core import OTHER_APP, OTHER_SLUG, hassio_entity
from .._hassio_updates_core import core_versions as core_versions
from .._hassio_updates_core import hassio_updates as hassio_updates
from .._tools_addons_core import Supervisor, app_info
from .._tools_addons_core import supervisor as supervisor
from .._tools_addons_core import target_app as target_app
from .._tools_updates_core import manage_updates

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SCRIPT = "scripts/app_changelog.py"
_spec = importlib.util.spec_from_file_location("app_changelog", _REPO_ROOT / _SCRIPT)
assert _spec and _spec.loader
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

# A release heading of the root changelog: its version and date.
_RELEASE = re.compile(r"^## v(\S+) \((\S+)\)$", re.MULTILINE)


def _heading(version: str) -> re.Pattern[str]:
    """A line Home Assistant cuts at for this version: any number of ``#``."""
    return re.compile(rf"^#* {re.escape(version)}$", re.MULTILINE)


async def test_an_app_update_shows_only_the_notes_of_the_pending_release(
    hass: HomeAssistant, hassio_updates: Supervisor, core_client: HomeAssistantClient
) -> None:
    """Home Assistant matched none of the changelog's headings and returned
    every release since the first one."""
    changelog = (_REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    (latest, released), (installed, _) = _RELEASE.findall(changelog)[:2]
    app = app_info(OTHER_SLUG, name=OTHER_APP, version=installed, version_latest=latest)
    install_apps(hassio_updates, [app])
    await hass.data[ADDONS_COORDINATOR].async_refresh()
    await hass.async_block_till_done()
    hassio_updates.reply(
        "GET",
        f"/store/addons/{OTHER_SLUG}/changelog",
        text=script.app_changelog(changelog),
    )
    entity = hassio_entity(hass, HassioAddonEntity, OTHER_APP)

    result = await manage_updates(
        core_client, action="get", entity_ids=[entity.entity_id]
    )

    notes = result["release_notes"]
    assert _heading(latest).match(notes)
    assert released in notes
    assert not _heading(installed).search(notes)


def test_the_app_version_has_its_heading_in_the_app_changelog() -> None:
    """Home Assistant cuts at the line that is exactly the version Supervisor
    reports, which the app's config.yaml sets."""
    config = yaml.safe_load(
        (_REPO_ROOT / "homeassistant-addon/config.yaml").read_text(encoding="utf-8")
    )
    changelog = (_REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert _heading(config["version"]).search(script.app_changelog(changelog))


@pytest.mark.parametrize(
    "app",
    ["homeassistant-addon-webhook-proxy", "homeassistant-addon-webhook-proxy-dev"],
)
def test_every_webhook_proxy_heading_is_a_bare_version(app: str) -> None:
    """These changelogs are written by hand, and Home Assistant starts an
    update's release notes only at a line that is exactly the new version;
    without one it shows the whole file. Whether the current version has a
    heading is not checked: the dev bump, promote and reset workflows raise
    the version without writing one."""
    changelog = (_REPO_ROOT / app / "CHANGELOG.md").read_text(encoding="utf-8")
    assert not re.findall(r"^## (?!\d\S*$).*", changelog, re.MULTILINE)


def _run_release_step(
    tmp_path: Path, changelog: str, version: str
) -> tuple[subprocess.CompletedProcess[str], Path, set[str]]:
    """The release job's step, run on a copy of the files it reads, with
    ``git`` stubbed to record what the step stages: its commit and push do not
    change what it writes. Returns the run, the app changelog it wrote and the
    staged paths."""
    workflow = yaml.safe_load(
        (_REPO_ROOT / ".github/workflows/semver-release.yml").read_text(
            encoding="utf-8"
        )
    )
    [run] = [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Write app changelog from root changelog"
    ]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    staged = tmp_path / "staged"
    (bin_dir / "git").write_text(
        '#!/bin/sh\n[ "$1" = add ] && shift && printf "%s\\n" "$@" >> "$STAGED"\n'
        "exit 0\n"
    )
    (bin_dir / "git").chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "homeassistant-addon").mkdir()
    shutil.copy(_REPO_ROOT / _SCRIPT, repo / _SCRIPT)
    (repo / "CHANGELOG.md").write_text(changelog, encoding="utf-8")

    completed = subprocess.run(
        ["bash", "-e", "-c", run],
        cwd=repo,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STAGED": str(staged),
            "VERSION": version,
        },
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return (
        completed,
        repo / "homeassistant-addon/CHANGELOG.md",
        {os.path.normpath(path) for path in staged.read_text().split()},
    )


def test_the_release_job_writes_the_app_changelog_with_the_script(
    tmp_path: Path,
) -> None:
    """A plain copy of the root changelog would bring the whole file back."""
    changelog = (_REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    [(latest, _), *_] = _RELEASE.findall(changelog)

    completed, written, staged = _run_release_step(tmp_path, changelog, latest)

    assert written.read_text(encoding="utf-8") == script.app_changelog(changelog)
    assert "homeassistant-addon/CHANGELOG.md" in staged
    assert "::warning::" not in completed.stdout


def test_a_release_heading_the_script_does_not_know_is_warned_about(
    tmp_path: Path,
) -> None:
    """A changelog template change left the released heading as it was, and
    the release went out silently with Home Assistant showing the whole
    changelog for the update."""
    changelog = (_REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    [(latest, released), *_] = _RELEASE.findall(changelog)
    changelog = changelog.replace(
        f"## v{latest} ({released})",
        f"## [v{latest}](https://example.invalid) ({released})",
        1,
    )

    completed, written, _ = _run_release_step(tmp_path, changelog, latest)

    assert "::warning::" in completed.stdout
    assert not _heading(latest).search(written.read_text(encoding="utf-8"))
