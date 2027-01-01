"""The ``include`` sections and their paging in ``ha_get_system_health``."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from .coercion import JSON_STRING_COERCION
from .system_health_sections import ZHA_FULL_LIMIT, ZHA_SUMMARY_LIMIT

HealthSections = Annotated[
    list[
        Literal[
            "repairs",
            "zha_network",
            "zha_network_full",
            "zwave_network",
            "thread_network",
            "matter_network",
            "integration_startup",
            "database_usage",
            "supervisor",
            "config_check",
            "dead_entities",
            "config_flows",
            "config_entry_health",
            "dhcp_devices",
            "ssdp_devices",
            "zeroconf_services",
            "serial_ports",
            "network_adapters",
            "http_config",
            "ip_bans",
            "webhooks",
        ]
    ]
    | None,
    JSON_STRING_COERCION,
    Field(
        description=(
            "Extra sections: 'repairs' (Repair items with "
            "the data the Repairs page reads and, with the HA-MCP component, "
            "Core's title and description; a statistics repair's data has its "
            "issue type and, for a changed unit, both units, and from Home "
            "Assistant 2027.1 ha_call_assist(llm_api='homeassistant', "
            "tool='recorder__validate_statistics') explains the types; "
            "active only unless include_dismissed_repairs=True); "
            f"'zha_network' (up to {ZHA_SUMMARY_LIMIT} devices with LQI "
            f"and RSSI), 'zha_network_full' (up to {ZHA_FULL_LIMIT} "
            "complete device records); "
            "'zwave_network' (Z-Wave JS driver "
            "connection, controller and node status); "
            "'thread_network' (the Thread datasets Home Assistant knows, "
            "and its OTBR border routers; no network keys); "
            "'matter_network' (what the Matter panel reads: Core's Matter "
            "config entry and network topology, nodes and connections "
            "capped at 50 each). With ha_mcp_tools, the ZHA, Z-Wave and "
            "Matter sections show Core's first enabled, non-ignored "
            "config entry and read the radio only while it is loaded; "
            "'supervisor' (Supervisor installs: resolution info with the "
            "unhealthy and unsupported reasons, and the Core and "
            "Supervisor container stats); 'integration_startup' (each "
            "integration's setup time in seconds, slowest first); "
            "'database_usage' (the recorder "
            "database size per table, entity and statistic, as the "
            "Storage card shows it, the 50 largest entities and "
            "statistics); "
            "'config_check' (validate the HA configuration, the "
            "pre-restart check ha_restart runs automatically; returns "
            "Core's {result: valid|invalid, errors, warnings}, the "
            "messages as one string or null; warnings alone stay "
            "valid); 'dead_entities' "
            "(orphaned/stale entity-registry entries: config_entry_orphans "
            "whose owning integration instance is gone, and stale_restored "
            "entries HA restored on startup that the loaded integration no "
            "longer provides, each with entity_id + platform for cleanup "
            "via ha_remove_entity; unknown-state entities and "
            "merely-offline devices are excluded); 'config_flows' (the "
            "config flows no user started: discovered devices and "
            "re-authentication requests); 'config_entry_health' (with "
            "the HA-MCP component: each entry "
            "the integration health dialog rates other than ok, with "
            "its rating: state, unavailable entities, Repairs issues, "
            "log errors and warnings, flows needing attention). "
            "From Home Assistant 2027.1, with the HA-MCP component: "
            "what Home Assistant has seen on the local network, set up or not: "
            "'dhcp_devices' (MAC, IP address, hostname), 'ssdp_devices' (UPnP) "
            "and 'zeroconf_services' (mDNS); 'serial_ports' (USB sticks and "
            "other ports, and what uses them); 'network_adapters'; "
            "'http_config' (the web server: port, HTTPS, proxies, login "
            "limits); 'ip_bans'; 'webhooks' (what can be called without a "
            "login; no webhook IDs)."
        )
    ),
]
DiscoveryOffset = Annotated[
    int,
    Field(
        description=(
            "The next page of 'dhcp_devices', 'ssdp_devices' or "
            "'zeroconf_services': that section's next_offset. It goes to each of "
            "these sections in include, so ask for one at a time."
        ),
        ge=0,
    ),
]
