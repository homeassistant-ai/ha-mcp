"""Embedded listener configuration."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools.const import (
    DEFAULT_SERVER_PORT,
    OPT_SERVER_PORT,
)

from .._embedded_server_core import embedded_server_env as embedded_server_env
from .._embedded_server_core import (
    new_manager,
)

pytestmark = pytest.mark.usefixtures("embedded_server_env")


async def test_the_port_option_is_the_port_the_server_listens_on(
    hass: HomeAssistant,
) -> None:
    custom, _ = await new_manager(hass, options={OPT_SERVER_PORT: 9999})
    default, _ = await new_manager(hass)

    assert custom.port == 9999
    assert default.port == DEFAULT_SERVER_PORT
    assert not default.is_running
