"""The network, hardware and web server sections of ``ha_get_system_health``,
each the whole answer of one of Core's own tools."""

from __future__ import annotations

from typing import Any

from .core_reads import CoreCall, ask_core_tools

# Core's tool for each section.
_SECTIONS = {
    "dhcp_devices": "dhcp__list_devices",
    "ssdp_devices": "ssdp__list_devices",
    "zeroconf_services": "zeroconf__list_services",
    "serial_ports": "usb__list_serial_ports",
    "network_adapters": "network__get_adapters",
    "http_config": "http__get_config",
    "ip_bans": "http__list_ip_bans",
    "webhooks": "webhook__list_webhooks",
}
CORE_TOOL_SECTIONS = _SECTIONS.keys()


async def add_core_tool_sections(
    client: Any, result: dict[str, Any], includes: set[str], offset: int
) -> None:
    # Core's tools that answer in pages take the offset; its others ignore it.
    page = {"offset": offset} if offset else {}
    calls = {
        section: CoreCall(tool, page)
        for section, tool in _SECTIONS.items()
        if section in includes
    }
    for section, answer in (await ask_core_tools(client, calls)).items():
        failed = {"error": answer.problem}
        result[section] = failed if answer.data is None else answer.data
