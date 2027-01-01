"""Read-only exemptions for radio management commands."""

from typing import Any

import pytest

from ha_mcp.read_only import READ_ONLY_EXEMPT_TOOLS


@pytest.mark.parametrize(
    ("args", "allowed"),
    [
        # Listing the radio's commands sends none of them.
        ({"radio": "zwave"}, True),
        ({"radio": "zwave", "command": "zwave_js/node_status", "data": {}}, True),
        ({"radio": "zwave", "command": "zwave_js/add_node"}, False),
        # Pure reads of node, group and network data, and the ping service.
        *(
            ({"radio": "zwave", "command": command}, True)
            for command in (
                "zwave_js/node_metadata",
                "zwave_js/node_capabilities",
                "zwave_js/node_alerts",
                "zwave_js/subscribe_node_statistics",
                "zwave_js.ping",
            )
        ),
        *(
            ({"radio": "zigbee", "command": command}, True)
            for command in (
                "zha/devices",
                "zha/groups",
                "zha/group",
                "zha/devices/groupable",
                "zha/devices/bindable",
                "zha/configuration",
            )
        ),
        ({"radio": "matter", "command": "matter/network_topology"}, True),
        ({"radio": "lorawan", "command": "lorawan/devices/list"}, True),
        # Not changing a device, but blocked: Core turns the radio off for the
        # neighbor read, the log stream starts the driver's log forwarding, a
        # backup holding the network key is created or listed, an mDNS scan is
        # started, and the dataset TLV holds the network key.
        ({"radio": "zwave", "command": "zwave_js/network_neighbors"}, False),
        ({"radio": "zwave", "command": "zwave_js/subscribe_log_updates"}, False),
        ({"radio": "zigbee", "command": "zha/network/backups/create"}, False),
        ({"radio": "zigbee", "command": "zha/network/backups/list"}, False),
        ({"radio": "thread", "command": "thread/discover_routers"}, False),
        ({"radio": "thread", "command": "thread/get_dataset_tlv"}, False),
        # A service that changes the network.
        ({"radio": "zigbee", "command": "zha.remove"}, False),
        # A command that is not a string is no read (and not hashable).
        ({"radio": "zwave", "command": ["zwave_js/node_status"]}, False),
    ],
)
def test_manage_radio(args: dict[str, Any], allowed: bool) -> None:
    rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_radio"].blocked_write
    assert (rule(args) is None) is allowed
