"""The network, hardware and web server sections of ha_get_system_health, read
from Core's own tools."""

from unittest.mock import MagicMock

import pytest
from homeassistant.components import webhook
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from zeroconf import DNSCache, DNSPointer

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_system import SystemTools

from ._core_llm_tools import before_2027_1, since_2027_1
from ._llm_api_helpers import set_up_core_apis

_HAP = "_hap._tcp.local."
_TYPE_PTR, _CLASS_IN = 12, 1
WEBHOOK_ID = "secret-webhook-id"
OTHER_ID = "other-secret-webhook-id"


@pytest.fixture
async def health(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> SystemTools:
    for domain in ("config", "system_health", "webhook", "network"):
        assert await async_setup_component(hass, domain, {})
    await set_up_core_apis(hass)
    return SystemTools(component_core_client)


async def _unused(*_: object) -> None:
    """A webhook handler no test calls."""


@since_2027_1
async def test_the_web_server_and_its_webhooks_are_read_without_the_secret_ids(
    hass: HomeAssistant, health: SystemTools
) -> None:
    webhook.async_register(hass, "automation", "Doorbell", WEBHOOK_ID, _unused)
    webhook.async_register(hass, "made_up", OTHER_ID, OTHER_ID, _unused)

    result = await health.ha_get_system_health(
        include=[
            "dhcp_devices",
            "http_config",
            "ip_bans",
            "webhooks",
            "network_adapters",
        ]
    )

    assert [hook["name"] for hook in result["webhooks"]["webhooks"]] == [
        "Doorbell",
        None,
    ]
    assert WEBHOOK_ID not in str(result)
    assert "stable" in result["http_config"]
    assert "bans" in result["ip_bans"]
    assert result["network_adapters"]["adapters"]
    # One section Core cannot answer leaves the others theirs.
    assert result["dhcp_devices"] == {"error": "The dhcp integration is not loaded"}


@since_2027_1
async def test_the_next_page_of_discovered_services_is_read_by_offset(
    hass: HomeAssistant, health: SystemTools, mock_async_zeroconf: MagicMock
) -> None:
    cache = DNSCache()
    cache.async_add_records(
        DNSPointer(_HAP, _TYPE_PTR, _CLASS_IN, 4500, f"Lamp {number:02}.{_HAP}")
        for number in range(51)
    )
    mock_async_zeroconf.zeroconf.cache = cache
    assert await async_setup_component(hass, "zeroconf", {})

    first = await health.ha_get_system_health(include=["zeroconf_services"])
    page = first["zeroconf_services"]
    rest = await health.ha_get_system_health(
        include=["zeroconf_services"], discovery_offset=page["next_offset"]
    )

    assert page["total"] == 51
    assert [service["name"] for service in rest["zeroconf_services"]["services"]] == [
        f"Lamp 50.{_HAP}"
    ]


async def test_a_section_whose_integration_is_not_loaded_says_so_beside_the_rest(
    health: SystemTools,
) -> None:
    result = await health.ha_get_system_health(include=["dhcp_devices", "config_flows"])

    assert result["dhcp_devices"] == {"error": "The dhcp integration is not loaded"}
    assert result["config_flows"] == {"flows": [], "count": 0}


async def test_an_offset_with_no_section_to_page_is_not_ignored_silently(
    health: SystemTools,
) -> None:
    result = await health.ha_get_system_health(discovery_offset=50)

    assert any("discovery_offset ignored" in said for said in result["warnings"])


@before_2027_1
async def test_an_older_core_names_the_version_a_section_needs(
    health: SystemTools,
) -> None:
    result = await health.ha_get_system_health(include=["network_adapters"])

    assert result["network_adapters"] == {
        "error": "network__get_adapters needs Home Assistant 2027.1 or newer"
    }


async def test_without_the_component_a_section_carries_the_install_advice(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    assert await async_setup_component(hass, "system_health", {})

    result = await SystemTools(core_client).ha_get_system_health(include=["webhooks"])

    assert "webhooks could not be read" in result["webhooks"]["error"]
