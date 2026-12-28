"""The app (add-on) proxies when Home Assistant is served over TLS.

Core is served with a self-signed certificate (``_tls_core.py``) in front of
the stand-in Supervisor (``_tools_addons_core.py``). With verification off
(``HA_VERIFY_SSL=false``) the proxies must reach the app through it; a
connection to the app's own container stays plain whatever Home Assistant's
scheme is.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import websocket_manager
from ha_mcp.config import reset_embedded_connection, set_embedded_connection

from .._tls_core import tls_core
from .._tools_addons_core import SLUG, Supervisor, manage
from .._tools_addons_core import app_route as app_route
from .._tools_addons_core import core_supervisor as core_supervisor
from .._tools_addons_core import supervisor as supervisor
from .._tools_addons_core import target_app as target_app


@pytest.fixture
async def unverified_client(
    hass: HomeAssistant,
    core_supervisor: Supervisor,
    hass_access_token: str,
    tmp_path: Path,
    socket_enabled: None,
) -> AsyncIterator[HomeAssistantClient]:
    """The server's client of a self-signed Core, verification off."""
    async with tls_core(hass, tmp_path) as url:
        client = HomeAssistantClient(
            base_url=url, token=hass_access_token, verify_ssl=False
        )
        try:
            yield client
        finally:
            try:
                await websocket_manager.disconnect()
            finally:
                await client.close()


@pytest.mark.parametrize("websocket", [False, True], ids=["http", "websocket"])
async def test_with_verification_off_a_self_signed_home_assistant_is_proxied(
    core_supervisor: Supervisor,
    unverified_client: HomeAssistantClient,
    websocket: bool,
) -> None:
    core_supervisor.running()
    core_supervisor.target.frames = ["hello"]

    result = await manage(unverified_client, slug=SLUG, path="/x", websocket=websocket)

    assert result["success"] is True
    [seen] = core_supervisor.target.requests
    # Core reports the scheme the request reached it over.
    assert seen.headers["X-Forwarded-Proto"] == "https"


@pytest.mark.parametrize("chosen_by", ["component", "user"])
async def test_an_app_websocket_warns_only_about_the_users_own_choice(
    chosen_by: str,
    core_supervisor: Supervisor,
    unverified_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The embedded server on an HTTPS Core blamed an HA_VERIFY_SSL the user
    never set on every WebSocket call to an app (#3545)."""
    core_supervisor.running()
    core_supervisor.target.frames = ["hello"]
    set_embedded_connection(
        unverified_client.base_url,
        unverified_client.token,
        verify_ssl=False if chosen_by == "component" else None,
    )

    try:
        with caplog.at_level(logging.WARNING, logger="ha_mcp.tools.tools_addons"):
            result = await manage(
                unverified_client, slug=SLUG, path="/x", websocket=True
            )
    finally:
        reset_embedded_connection()

    assert result["success"] is True
    warnings = [
        r
        for r in caplog.records
        if r.name == "ha_mcp.tools.tools_addons"
        and "TLS verification" in r.getMessage()
    ]
    assert bool(warnings) is (chosen_by == "user"), warnings


async def test_a_direct_port_websocket_stays_plain_beside_a_tls_home_assistant(
    core_supervisor: Supervisor, unverified_client: HomeAssistantClient
) -> None:
    core_supervisor.running()
    core_supervisor.target.frames = ["hello"]

    result = await manage(
        unverified_client,
        slug=SLUG,
        path="/ws",
        websocket=True,
        port=core_supervisor.target.port,
    )

    assert result["messages"] == ["hello"]
