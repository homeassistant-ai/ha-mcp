"""Wait for Supervisor's existing Core job before requesting another restart."""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from ha_mcp.client.rest_client import HomeAssistantClient

from ...e2e import _conftest_topology as topology
from ...e2e._conftest_topology import wait_for_core_job
from .._supervisor_core import (
    SUPERVISOR,
    core_restart_jobs,
    load_supervisor_api,
    supervisor_requests,
)


@pytest.fixture(autouse=True)
def _haos_runtime_import_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


@pytest.mark.parametrize("nested", [False, True])
async def test_core_job_wait_observes_completion(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
    nested: bool,
) -> None:
    await load_supervisor_api(hass, aioclient_mock, monkeypatch, {})
    polls = 0

    async def answer_jobs(
        method: str, url: Any, data: Any
    ) -> AiohttpClientMockResponse:
        nonlocal polls
        polls += 1
        jobs = core_restart_jobs(done=polls > 1, nested=nested)
        return AiohttpClientMockResponse(
            method,
            url,
            status=200,
            text=json.dumps({"result": "ok", "data": jobs}),
            headers={"Content-Type": "application/json"},
        )

    aioclient_mock.get(f"http://{SUPERVISOR}/jobs/info", side_effect=answer_jobs)
    sleep = Mock()
    monkeypatch.setattr(
        topology, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleep)
    )

    await asyncio.to_thread(
        wait_for_core_job,
        {"base_url": core_client.base_url, "token": core_client.token},
    )

    assert supervisor_requests(aioclient_mock) == [("get", "/jobs/info")] * 2
    sleep.assert_called_once_with(1)


async def test_core_job_wait_is_bounded(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await load_supervisor_api(
        hass,
        aioclient_mock,
        monkeypatch,
        {("get", "/jobs/info"): core_restart_jobs(done=False)},
    )
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(
        topology,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep),
    )

    with pytest.raises(
        RuntimeError,
        match=r"previous Core job did not finish.*home_assistant_core_restart",
    ):
        await asyncio.to_thread(
            wait_for_core_job,
            {"base_url": core_client.base_url, "token": core_client.token},
            timeout=2,
        )
    # One poll per second of the two-second budget, then the named failure.
    assert supervisor_requests(aioclient_mock) == [("get", "/jobs/info")] * 2
