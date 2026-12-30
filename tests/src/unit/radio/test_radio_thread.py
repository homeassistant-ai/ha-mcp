"""``ha_manage_radio`` sending Thread and OTBR commands, and the ``thread_network``
section of ``ha_get_system_health``, on real Home Assistant Core.

Core's own ``thread`` and ``otbr`` integrations run here and answer every
``thread/*`` and ``otbr/*`` command. Only the border router itself is replaced,
as Core's own otbr tests replace it: the ``python_otbr_api.OTBR`` methods that
talk to the router's REST API return what a router reports, and mDNS runs on
Core's mocked zeroconf. The dataset TLVs are device data, taken from Core's
otbr and thread tests.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import python_otbr_api
from homeassistant.components import thread
from homeassistant.components.otbr.const import DOMAIN as OTBR_DOMAIN
from homeassistant.components.thread.dataset_store import DatasetStore, async_get_store
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_integrations import IntegrationTools
from ha_mcp.tools.tools_radio import RadioTools
from ha_mcp.tools.tools_system import SystemTools

from .._client_spies import sent_messages
from .._tool_errors import error_body

# A border router reached over its REST API; not the multiprotocol app's
# host, so Core lets it change channel.
OTBR_URL = "http://core-openthread-border-router:8081"
EXTENDED_ADDRESS = bytes.fromhex("AEEB2F594B570BBF")
BORDER_AGENT_ID = bytes.fromhex("230C6A1AC57F6F4BE262ACF32E5EF52C")
# The network the border router runs: channel 15, extended PAN F642646DA209B1D0.
ROUTER_DATASET = (
    "0E080000000000010000000300000F35060004001FFFE00208F642646DA209B1D00708FDF57B5A"
    "0FE2AAF60510DE98B5BA1A528FEE049D4B4B01835375030D4F70656E5468726561642048410102"
    "25A40410F5DD18371BFD29E1A601EF6FFAD94C030C0402A0F7F8"
)
# Another network the user shared with Home Assistant.
OTHER_DATASET = (
    "0E080000000000010000000300000F35060004001FFFE0020811111111222222330708FDAD70BF"
    "E5AA15DD051000112233445566778899AABBCCDDEEFF030E486f6d65417373697374616e742101"
    "0212340410445F2B5CA6F2A93A55CE570A70EFEECB0C0402A0F7F8"
)


@pytest.fixture(autouse=True)
def use_mocked_zeroconf(mock_async_zeroconf: MagicMock) -> None:
    """Core's thread and otbr integrations use mDNS, here Core's mocked zeroconf."""


@pytest.fixture
def radio(core_client: HomeAssistantClient) -> RadioTools:
    return RadioTools(core_client)


@pytest.fixture
def border_router() -> Iterator[dict[str, AsyncMock]]:
    """The border router's REST API, as ``python_otbr_api`` reads it."""
    device = {
        "get_border_agent_id": AsyncMock(return_value=BORDER_AGENT_ID),
        "get_extended_address": AsyncMock(return_value=EXTENDED_ADDRESS),
        "get_active_dataset_tlvs": AsyncMock(
            return_value=bytes.fromhex(ROUTER_DATASET)
        ),
        "get_active_dataset": AsyncMock(
            return_value=python_otbr_api.ActiveDataSet(
                channel=15, extended_pan_id="F642646DA209B1D0"
            )
        ),
        "get_coprocessor_version": AsyncMock(
            return_value="SL-OPENTHREAD/2.4.4.0_GitHub-7074a43e4; EFR32"
        ),
        "set_enabled": AsyncMock(return_value=None),
        "factory_reset": AsyncMock(return_value=None),
        "create_active_dataset": AsyncMock(return_value=None),
        "set_active_dataset_tlvs": AsyncMock(return_value=None),
        "set_channel": AsyncMock(return_value=None),
    }
    with patch.multiple(python_otbr_api.OTBR, **device):
        yield device


@pytest.fixture
async def dataset_store(hass: HomeAssistant) -> DatasetStore:
    """Core's thread integration holding the router's network and one other.

    The router's network is already known before the OTBR entry loads, so
    loading it does not start Core's 30-second preferred-network discovery.
    """
    assert await async_setup_component(hass, thread.DOMAIN, {})
    for tlv in (ROUTER_DATASET, OTHER_DATASET):
        await thread.async_add_dataset(hass, "Google", tlv)
    return await async_get_store(hass)


@pytest.fixture
async def otbr_entry_id(
    hass: HomeAssistant,
    dataset_store: DatasetStore,
    border_router: dict[str, AsyncMock],
    aioclient_mock: AiohttpClientMocker,
) -> str:
    """One OTBR config entry, loaded by Core; any unpatched REST call fails."""
    assert await async_setup_component(hass, "config", {})
    entry = MockConfigEntry(
        domain=OTBR_DOMAIN,
        data={"url": OTBR_URL},
        title="OpenThread Border Router",
        unique_id=BORDER_AGENT_ID.hex(),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry.entry_id


async def test_otbr_info_returns_the_border_routers_without_the_network_key(
    radio: RadioTools, otbr_entry_id: str
) -> None:
    """Core's answer carries each router's active dataset, which holds the
    Thread network key and PSKc; the tool drops that field."""
    out = await radio.ha_manage_radio(radio="thread", command="otbr/info")

    assert out["radio"] == "thread"
    router = out["result"][EXTENDED_ADDRESS.hex()]
    assert router["url"] == OTBR_URL
    assert "active_dataset_tlvs" not in router


async def test_the_bridge_itself_returns_cores_answer_unfiltered(
    core_client: HomeAssistantClient, otbr_entry_id: str
) -> None:
    """The control for the test above: Core does send the dataset."""
    out = await IntegrationTools(core_client).ha_set_integration(
        entry_id=otbr_entry_id, ws_command="otbr/info"
    )

    router = out["result"][EXTENDED_ADDRESS.hex()]
    assert router["active_dataset_tlvs"] == ROUTER_DATASET.lower()


async def test_a_command_that_needs_confirm_runs_only_with_it_on_the_bridge(
    hass: HomeAssistant, core_client: HomeAssistantClient, dataset_store: DatasetStore
) -> None:
    """ha_set_integration(ws_command=...) holds the confirm gate
    ha_manage_radio has."""
    assert await async_setup_component(hass, "config", {})
    [entry] = hass.config_entries.async_entries(thread.DOMAIN)
    other = next(
        dataset_id
        for dataset_id in dataset_store.datasets
        if dataset_id != dataset_store.preferred_dataset
    )
    tools = IntegrationTools(core_client)
    call = {
        "entry_id": entry.entry_id,
        "ws_command": "thread/delete_dataset",
        "ws_data": {"dataset_id": other},
    }

    with pytest.raises(ToolError) as exc:
        await tools.ha_set_integration(**call)
    assert "confirm=True" in str(exc.value)
    assert other in dataset_store.datasets

    await tools.ha_set_integration(**call, confirm=True)
    assert other not in dataset_store.datasets


async def test_a_thread_command_returns_cores_datasets(
    radio: RadioTools, dataset_store: DatasetStore
) -> None:
    out = await radio.ha_manage_radio(radio="thread", command="thread/list_datasets")

    listed = [dataset["dataset_id"] for dataset in out["result"]["datasets"]]
    assert listed == list(dataset_store.datasets)


async def test_a_refused_entry_read_is_cores_error(radio: RadioTools) -> None:
    """Without Core's ``config`` integration the listing's entry read is refused."""
    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(radio="thread")

    assert "config_entries/get failed" in str(exc.value)


async def test_without_otbr_core_answers_that_it_has_no_such_command(
    hass: HomeAssistant, core_client: HomeAssistantClient, radio: RadioTools
) -> None:
    """The command goes to Core as given, with no entry lookup of its own."""
    with sent_messages(core_client) as sent, pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(radio="thread", command="otbr/info")

    assert error_body(exc)["ha_error_code"] == "unknown_command"
    assert [call.args[0]["type"] for call in sent.await_args_list] == ["otbr/info"]


async def test_the_listing_names_each_integrations_entry(
    hass: HomeAssistant, radio: RadioTools, otbr_entry_id: str
) -> None:
    """Without the component the commands are not listed, the entries are."""
    [thread_entry] = hass.config_entries.async_entries(thread.DOMAIN)

    out = await radio.ha_manage_radio(radio="thread")

    assert {
        domain: [(e["entry_id"], e["state"]) for e in entries]
        for domain, entries in out["entries"].items()
    } == {
        "thread": [(thread_entry.entry_id, "loaded")],
        "otbr": [(otbr_entry_id, "loaded")],
    }
    assert out["commands"] == {}
    (warning,) = out["warnings"]
    assert "WebSocket commands is unavailable" in warning


async def _thread_network(hass: HomeAssistant, client: HomeAssistantClient) -> Any:
    assert await async_setup_component(hass, "system_health", {})
    result = await SystemTools(client).ha_get_system_health(include=["thread_network"])
    return result["thread_network"]


async def test_system_health_lists_datasets_and_routers_without_the_network_key(
    hass: HomeAssistant, core_client: HomeAssistantClient, otbr_entry_id: str
) -> None:
    section = await _thread_network(hass, core_client)

    assert not {"error", "datasets_error", "border_routers_error"} & set(section)
    assert (section["dataset_count"], section["border_router_count"]) == (2, 1)
    assert all({"preferred", "source"} <= set(d) for d in section["datasets"])
    router = section["border_routers"][0]
    assert router["extended_address"] == EXTENDED_ADDRESS.hex()
    assert router["url"] == OTBR_URL
    assert "active_dataset_tlvs" not in router


async def test_system_health_keeps_the_datasets_when_no_otbr_is_loaded(
    hass: HomeAssistant, core_client: HomeAssistantClient, dataset_store: DatasetStore
) -> None:
    section = await _thread_network(hass, core_client)

    assert "error" not in section
    assert section["dataset_count"] == 2
    assert (section["border_routers"], section["border_router_count"]) == ([], 0)
    assert "OTBR border routers not available" in section["border_routers_error"]


async def test_system_health_reports_both_refusals_without_thread(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    section = await _thread_network(hass, core_client)

    assert "error" not in section
    assert (section["dataset_count"], section["border_router_count"]) == (0, 0)
    assert "Thread datasets not available" in section["datasets_error"]
    assert "OTBR border routers not available" in section["border_routers_error"]
