"""The best-effort flow aborts after a failure, on a real ``hass``.

A cleanup abort must reach Home Assistant even inside a cancelled scope, and
its own failure is logged without hiding the error that caused it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import anyio
import probatio
import pytest
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, mock_config_flow

from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.tools.config_entry_flow import CreationFlowError, recreate_flow_helper
from ha_mcp.tools.config_entry_flow_introspect import (
    abort_failed_flow,
    abort_failed_flow_type_only,
)

from .._mock_flow_integration import mock_flow_integration, open_flow_ids

_DOMAIN = "flow_abort_probe"


def _form(flow: Any, step_id: str, **kwargs: Any) -> Any:
    schema = probatio.Schema({probatio.Optional("host"): selector.TextSelector()})
    return flow.async_show_form(step_id=step_id, data_schema=schema, **kwargs)


class _PlaneFlow(ConfigSubentryFlow):
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return _form(self, "user")


class _ConfigFlow(ConfigFlow):
    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            if user_input.get("host") == "refuse":
                return _form(self, "user", errors={"host": "invalid"})
            if user_input.get("host") == "abort":
                return self.async_abort(reason="gone")
        return _form(self, "user")

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {"plane": _PlaneFlow}


@pytest.fixture
def probe(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    mock_flow_integration(hass, _DOMAIN, tmp_path, monkeypatch)
    with mock_config_flow(_DOMAIN, _ConfigFlow):
        yield


@pytest.fixture
async def client(
    hass: HomeAssistant, core_client: HomeAssistantClient, probe: None
) -> AsyncIterator[HomeAssistantClient]:
    assert await async_setup_component(hass, "config", {})
    yield core_client
    await hass.async_block_till_done()


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    config_entry = MockConfigEntry(domain=_DOMAIN, data={"host": "10.0.0.1"})
    config_entry.add_to_hass(hass)
    return config_entry


async def _opened(
    client: HomeAssistantClient, kind: str, entry: MockConfigEntry
) -> tuple[str, Callable[[str], Awaitable[Any]]]:
    """A flow of ``kind`` opened in Core, and the client call that aborts it."""
    if kind == "setup":
        step = await client.start_config_flow(_DOMAIN)
        return step["flow_id"], client.abort_config_flow
    step = await client.start_config_subentry_flow(entry.entry_id, "plane")
    return step["flow_id"], client.abort_config_subentry_flow


# An anyio cancel scope re-delivers cancellation at every later await, so the
# abort must be shielded to reach Home Assistant.
@pytest.mark.parametrize(
    "abort_after_error",
    [
        partial(abort_failed_flow, kind="flow"),
        # The helper recreation cleanup's abort.
        partial(abort_failed_flow_type_only, msg="cleanup failed (%s)"),
    ],
    ids=["failed-flow", "helper-recreation"],
)
@pytest.mark.parametrize("kind", ["setup", "subentry"])
async def test_best_effort_abort_is_sent_inside_a_cancelled_scope(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    entry: MockConfigEntry,
    kind: str,
    abort_after_error: Callable[..., Awaitable[None]],
) -> None:
    flow_id, abort = await _opened(client, kind, entry)

    with anyio.CancelScope() as scope:
        scope.cancel()
        await abort_after_error(abort, flow_id)

    assert open_flow_ids(hass) == []


async def test_a_failed_abort_after_an_error_logs_its_traceback(
    client: HomeAssistantClient, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch.object(
            client,
            "abort_config_subentry_flow",
            AsyncMock(side_effect=HomeAssistantConnectionError("ws down")),
        ),
        caplog.at_level("WARNING"),
    ):
        await abort_failed_flow(
            client.abort_config_subentry_flow, "f1", kind="config subentry flow"
        )

    (record,) = [r for r in caplog.records if "f1" in r.getMessage()]
    assert record.getMessage().startswith(
        "Failed to abort config subentry flow f1 after error"
    )
    assert record.exc_info is not None


@pytest.mark.parametrize(
    ("host", "reason", "level", "error_type"),
    [
        # The refused form is still open; its abort gets no answer.
        ("refuse", "validation_failed", "WARNING", "HomeAssistantConnectionError"),
        # Core already ended the flow: its abort meets Core's 404.
        ("abort", "flow_aborted", "DEBUG", "HomeAssistantAPIError"),
    ],
    ids=["failed", "gone"],
)
async def test_a_helper_recreation_abort_logs_the_error_type_only(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
    host: str,
    reason: str,
    level: str,
    error_type: str,
) -> None:
    # The error's text may echo the snapshot's values.
    with ExitStack() as stack:
        if host == "refuse":
            stack.enter_context(
                patch.object(
                    client,
                    "abort_config_flow",
                    AsyncMock(
                        side_effect=HomeAssistantConnectionError("PRIVATE_TEST_PAYLOAD")
                    ),
                )
            )
        stack.enter_context(caplog.at_level(logging.DEBUG))
        with pytest.raises(CreationFlowError):
            await recreate_flow_helper(client, _DOMAIN, {"host": host})

    (record,) = [r for r in caplog.records if "cleanup failed" in r.getMessage()]
    assert record.levelname == level
    assert re.fullmatch(
        rf"Helper recreation flow \w+ cleanup failed \(reason={reason}, "
        rf"error_type={error_type}\)",
        record.getMessage(),
    )
    assert "PRIVATE_TEST_PAYLOAD" not in caplog.text
