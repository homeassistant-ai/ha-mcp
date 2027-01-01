"""Read Only Mode: the integration reads run and open no flow.

An integration with an options flow is registered in a real ``hass``; the
tools read it through ``core_client``, so every answer is Core's own.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

import probatio
import pytest
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.read_only import read_only_request
from ha_mcp.tools.integration_entry_detail import fetch_entry_options_with_status
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_integrations import IntegrationTools

_DOMAIN = "readonly_flow_reads"


def _host_schema() -> probatio.Schema:
    return probatio.Schema({probatio.Optional("host"): selector.TextSelector()})


class _OptionsFlow(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                _host_schema(), self.config_entry.options
            ),
        )


class _ConfigFlow(ConfigFlow):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return _OptionsFlow()


@pytest.fixture
async def entry(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> AsyncIterator[MockConfigEntry]:
    """A config entry whose integration has an options flow."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "logger", {})
    mock_integration(hass, MockModule(_DOMAIN))
    mock_platform(hass, f"{_DOMAIN}.config_flow")
    config_entry = MockConfigEntry(domain=_DOMAIN, options={"host": "h"})
    config_entry.add_to_hass(hass)
    with mock_config_flow(_DOMAIN, _ConfigFlow):
        yield config_entry


async def test_read_only_runs_the_entry_read(
    hass: HomeAssistant, core_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    tools = IntegrationTools(core_client)

    options = hass.config_entries.options
    with (
        read_only_request(),
        patch.object(
            options, "async_init", AsyncMock(wraps=options.async_init)
        ) as start,
    ):
        result = await tools.ha_get_integration(
            entry_id=entry.entry_id, include_subentries=True
        )

    assert result["success"] is True
    assert result["entry"]["entry_id"] == entry.entry_id
    start.assert_not_awaited()


async def test_read_only_runs_the_domain_list_read(
    hass: HomeAssistant, core_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    tools = IntegrationTools(core_client)

    options = hass.config_entries.options
    with (
        read_only_request(),
        patch.object(
            options, "async_init", AsyncMock(wraps=options.async_init)
        ) as start,
    ):
        result = await tools.ha_get_integration(domain=_DOMAIN)

    assert result["success"] is True
    assert [row["entry_id"] for row in result["entries"]] == [entry.entry_id]
    start.assert_not_awaited()


async def test_read_only_options_probe_reads_the_options_flow(
    hass: HomeAssistant, core_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    with read_only_request():
        options, read = await fetch_entry_options_with_status(
            core_client, entry.entry_id
        )

    assert (options, read) == ({"host": "h"}, True)
    assert hass.config_entries.options.async_progress() == []


async def test_read_only_is_not_named_as_why_a_helper_search_is_partial(
    core_client: HomeAssistantClient,
) -> None:
    # No input_* helper integration is set up, so Core answers each list with
    # an error and the helper backends count as not scanned.
    tools = SmartSearchTools(client=core_client, fuzzy_threshold=60)

    with read_only_request():
        response = await tools.deep_search("kitchen", search_types=["helper"])

    assert "OptionsFlow could not be read" in response["partial_reason"]
