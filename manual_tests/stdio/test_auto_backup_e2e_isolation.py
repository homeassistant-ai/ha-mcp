"""Manual Local stdio diagnostics."""

import inspect
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from ha_mcp import config
from ha_mcp.client.rest_client import HomeAssistantClient
from tests.src.e2e import conftest as e2e_fixtures
from tests.src.e2e.utilities.assertions import parse_mcp_result
from tests.src.e2e.workflows.auto_backup import conftest as backup_fixtures
from tests.src.unit.test_auto_backup_e2e_isolation import (
    developer_home as developer_home,
)


@pytest.mark.parametrize("backend", ["haos_stdio"])
def test_backup_fixture_preserves_out_of_process_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    monkeypatch.setenv("HAMCP_BACKUP_DIR", "/server/backups")
    reset = Mock()
    monkeypatch.setattr(config, "reset_global_settings", reset)
    fixture = contextmanager(inspect.unwrap(backup_fixtures.isolate_edit_backups))
    with fixture(monkeypatch, tmp_path, {"backend": backend}):
        assert os.environ["HAMCP_BACKUP_DIR"] == "/server/backups"
        reset.assert_not_called()
    assert os.environ["HAMCP_BACKUP_DIR"] == "/server/backups"
    reset.assert_not_called()
    assert not (tmp_path / "backups").exists()


@pytest.mark.usefixtures("developer_home")
async def test_the_stdio_server_keeps_its_backups_in_its_disposable_directory(
    core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """The stdio lanes run the installed ``ha-mcp`` with an environment of its
    own: the developer's backup setting does not reach it, and its config
    directory alone would still let the legacy store in their home be chosen."""
    config_dir = tmp_path / "stdio"
    fixture = inspect.unwrap(e2e_fixtures.stdio_mcp_client)
    clients = fixture(
        {"base_url": core_client.base_url, "token": core_client.token}, config_dir
    )

    client = await anext(clients)
    try:
        result = await client.call_tool(
            "ha_manage_backup", {"scope": "edits", "action": "list"}
        )
    finally:
        await clients.aclose()

    assert parse_mcp_result(result)["data"]["backup_dir"] == str(config_dir / "backups")
