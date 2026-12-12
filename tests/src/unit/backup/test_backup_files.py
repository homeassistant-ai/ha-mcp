"""A file snapshot keeps line endings as stored when the component can.

Home Assistant's config directory is this test's ``tmp_path``, and Core sets
the File & YAML Tools entry up, which registers its ``read_file`` service and
the ``ha_mcp_tools/*`` commands the server reads the component's capabilities
from.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools.config_flow import HaMcpToolsConfigFlow
from custom_components.ha_mcp_tools.const import DOMAIN, TOOLS_ENTRY_TITLE
from ha_mcp.backup_manager import BackupManager, get_backup_manager
from ha_mcp.client.rest_client import HomeAssistantClient

CRLF = "a: 1\r\nb: 2\r\n"


@pytest.fixture
def crlf_files(hass_config_dir: str) -> None:
    """A stylesheet and ``configuration.yaml`` saved with CRLF line endings."""
    for path in ("www/a.css", "configuration.yaml"):
        target = Path(hass_config_dir, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(CRLF.encode())


@pytest.fixture
async def manager(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tmp_path: Path,
    crlf_files: None,
) -> BackupManager:
    """A backup manager on a ``hass`` with the File & YAML Tools entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=TOOLS_ENTRY_TITLE,
        version=HaMcpToolsConfigFlow.VERSION,
        minor_version=HaMcpToolsConfigFlow.MINOR_VERSION,
        data={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    settings = SimpleNamespace(
        enable_auto_backup=True,
        auto_backup_throttle_minutes=0,
        auto_backup_retain_per_entity=5,
        auto_backup_dir=str(tmp_path / "backups"),
    )
    return get_backup_manager(core_client, settings)


async def _snapshot_content(manager: BackupManager, domain: str, path: str) -> str:
    captured = await manager.maybe_snapshot(domain, path, force=True)
    assert captured is not None
    content = manager.read_snapshot(captured.name)["config"]
    assert isinstance(content, str)
    return content


@pytest.mark.parametrize(
    ("domain", "path"), [("file", "www/a.css"), ("yaml_file", "configuration.yaml")]
)
async def test_a_file_snapshot_restores_crlf_exactly(
    manager: BackupManager, domain: str, path: str
) -> None:
    """A snapshot that turned CRLF into LF would restore a different file."""
    assert await _snapshot_content(manager, domain, path) == CRLF
