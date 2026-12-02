"""Read-only exemptions for radio management commands."""

from typing import Any

import pytest

from ha_mcp.read_only import READ_ONLY_EXEMPT_TOOLS


@pytest.mark.parametrize(
    ("args", "allowed"),
    [
        # Listing the radio's commands sends none of them.
        ({"radio": "zwave"}, True),
        ({"radio": "zwave", "command": "zwave_js/node_status", "device_id": "d"}, True),
        ({"radio": "zwave", "command": "zwave_js/add_node"}, False),
        # Not changing a device, but blocked: a backup holding the network
        # key is created, and an mDNS scan is started.
        ({"radio": "zigbee", "command": "zha/network/backups/create"}, False),
        ({"radio": "thread", "command": "thread/discover_routers"}, False),
    ],
)
def test_manage_radio(args: dict[str, Any], allowed: bool) -> None:
    rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_radio"].blocked_write
    assert (rule(args) is None) is allowed
