"""The stable app's changelog, as the release workflow writes it, lets Home
Assistant cut an app update's release notes to the pending versions (#3301).

Core's own ``hassio`` integration reads the changelog from the stand-in
Supervisor (``_hassio_updates_core``); the root ``CHANGELOG.md`` is the input.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import yaml
from homeassistant.components.hassio.const import ADDONS_COORDINATOR
from homeassistant.components.hassio.entity import HassioAddonEntity
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient

from ._hassio_core import install_apps
from ._hassio_updates_core import OTHER_APP, OTHER_SLUG, hassio_entity
from ._hassio_updates_core import core_versions as core_versions
from ._hassio_updates_core import hassio_updates as hassio_updates
from ._tools_addons_core import Supervisor, app_info
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app
from ._tools_updates_core import manage_updates

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = "scripts/app_changelog.py"
_spec = importlib.util.spec_from_file_location("app_changelog", _REPO_ROOT / _SCRIPT)
assert _spec and _spec.loader
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

# A release heading of the root changelog: its version and date.
_RELEASE = re.compile(r"^## v(\S+) \((\S+)\)$", re.MULTILINE)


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
    assert notes.startswith(f"## {latest}\n")
    assert released in notes
    assert f"## {installed}" not in notes


def test_the_app_version_has_its_heading_in_the_app_changelog() -> None:
    """Home Assistant cuts at the line that is exactly the version Supervisor
    reports, which the app's config.yaml sets."""
    config = yaml.safe_load(
        (_REPO_ROOT / "homeassistant-addon/config.yaml").read_text(encoding="utf-8")
    )
    changelog = (_REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"\n## {config['version']}\n" in script.app_changelog(changelog)


def test_the_script_writes_the_app_changelog_from_the_command_line(
    tmp_path: Path,
) -> None:
    """The release job runs the script, not the function."""
    source = _REPO_ROOT / "CHANGELOG.md"
    target = tmp_path / "CHANGELOG.md"
    subprocess.run(
        [sys.executable, str(_REPO_ROOT / _SCRIPT), str(source), str(target)],
        check=True,
    )
    assert target.read_text(encoding="utf-8") == script.app_changelog(
        source.read_text(encoding="utf-8")
    )


def test_the_release_workflow_writes_the_app_changelog_with_the_script() -> None:
    """A plain copy of the root changelog would bring the whole file back."""
    workflow = yaml.safe_load(
        (_REPO_ROOT / ".github/workflows/semver-release.yml").read_text(
            encoding="utf-8"
        )
    )
    [run] = [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Copy changelog to addon directory"
    ]
    lines = [line.strip() for line in run.splitlines()]
    assert f"python3 {_SCRIPT} CHANGELOG.md homeassistant-addon/CHANGELOG.md" in lines
