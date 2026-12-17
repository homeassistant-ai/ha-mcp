"""A HAOS worker's session logs are read even when a test left Core on TLS.

Core's own ``hassio`` integration serves ``/api/hassio/core/logs`` in front of
the Supervisor ``aioclient_mock`` answers (``_supervisor_logs_core``), and
``tls_core`` serves that Core over TLS, as ``haos_only/test_zz_manage_app_tls.py``
leaves it when it fails to restore HTTP.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient
from tests.src.e2e import _conftest_haos
from tests.src.e2e._conftest_haos import _dump_haos_session_logs

from .._supervisor_logs_core import Supervisor
from .._supervisor_logs_core import core_proxy as core_proxy
from .._tls_core import tls_core


# The TLS listener's shutdown timer for the plain-HTTP request it dropped.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_core_left_on_tls_still_has_its_log_read(
    hass: HomeAssistant,
    socket_enabled: None,
    core_proxy: Supervisor,
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_conftest_haos, "HAOS_DIAGNOSTICS_DIR", tmp_path / "out")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    core_proxy.reply("what Core said")

    async with tls_core(hass, tmp_path) as url:
        await hass.async_add_executor_job(
            _dump_haos_session_logs,
            url.replace("https://", "http://", 1),
            core_client.token,
            False,
        )

    log = tmp_path / "out" / "gw1" / "ha-core-runtime.log"
    assert log.read_text() == "what Core said"
