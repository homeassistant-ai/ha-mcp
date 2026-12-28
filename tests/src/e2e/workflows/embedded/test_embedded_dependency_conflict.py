"""A Core integration and HA-MCP use incompatible uncalled-for releases independently."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

import pytest
import requests
from test_constants import HA_TEST_IMAGE, TEST_TOKEN

from ha_mcp.client.websocket_client import HomeAssistantWebSocketClient

from .test_embedded_server import (
    _ENTRY_ID,
    _READY_TIMEOUT_S,
    _docker_available,
    _initialize,
    _mcp_post,
    _parse_mcp,
    _seed_config,
    _wait_http_ok,
)

pytestmark = [
    pytest.mark.slow,
    pytest.mark.container_only,
    pytest.mark.timeout(_READY_TIMEOUT_S + 480),
]
_DOMAIN = "foreign_dependency"
_ENTITY = "sensor.foreign_dependency"
_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}
_LOGGER = logging.getLogger(__name__)

# The same public import that was downgraded under HA-MCP in issue #2239.
# Core installs this integration's manifest requirement and executes its setup.
_SETUP = """
from importlib.metadata import distribution
from pathlib import Path

def check_type():
    from beartype.roar import BeartypeCallHintParamViolation
    from .probe import echo
    try:
        echo("invalid")
    except BeartypeCallHintParamViolation:
        result = "enforced"
    else:
        result = "unchecked"
    installed, attributes = dependency_state()
    return result, {"installed_version": installed, **attributes}

def dependency_state():
    import uncalled_for
    dist = distribution("uncalled-for")
    return dist.version, {
        "module": uncalled_for.__name__,
        "origin": str(Path(uncalled_for.__file__).resolve()),
        "installed_origin": str(dist.locate_file("uncalled_for/__init__.py").resolve()),
        "has_call_argument": hasattr(uncalled_for, "CallArgument"),
    }

def load_foreign_dependency():
    from beartype.claw import beartype_package
    beartype_package(__name__)
    return dependency_state()

async def async_setup(hass, config):
    installed, attributes = await hass.async_add_executor_job(load_foreign_dependency)

    async def check(call):
        result, attributes = await hass.async_add_executor_job(check_type)
        hass.states.async_set("sensor.foreign_dependency_type_check", result, attributes, context=call.context)

    hass.services.async_register("foreign_dependency", "check_type", check)
    hass.states.async_set("sensor.foreign_dependency", installed, attributes)
    return True

async def async_setup_entry(hass, entry):
    return True
"""
_FLOW = """
from homeassistant.config_entries import ConfigFlow

class ForeignFlow(ConfigFlow, domain="foreign_dependency"):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        return self.async_create_entry(title="Foreign dependency", data={})
"""


def _stage_other_integration(config: Path, *, first: bool) -> None:
    integration = config / "custom_components" / _DOMAIN
    integration.mkdir()
    manifest = {
        "domain": _DOMAIN,
        "name": "Foreign dependency",
        "version": "1.0.0",
        "codeowners": [],
        "config_flow": True,
        "requirements": ["beartype==0.22.6", "uncalled-for==0.2.0"],
        "documentation": "https://example.invalid/foreign_dependency",
    }
    (integration / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (integration / "__init__.py").write_text(_SETUP, encoding="utf-8")
    (integration / "config_flow.py").write_text(_FLOW, encoding="utf-8")
    (integration / "probe.py").write_text(
        "def echo(value: int) -> int:\n    return value\n", encoding="utf-8"
    )
    if first:
        with (config / "configuration.yaml").open("a", encoding="utf-8") as stream:
            stream.write(f"\n{_DOMAIN}:\n")


def _wait_for_embedded(base: str) -> str | None:
    deadline = time.monotonic() + _READY_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            ready, session = _initialize(base)
        except (requests.ConnectionError, requests.Timeout) as err:
            _LOGGER.debug("Embedded MCP initialization pending: %s", err)
            ready = False
        if ready:
            return session
        time.sleep(2)
    raise AssertionError(
        f"Embedded server did not initialize within {_READY_TIMEOUT_S}s"
    )


def _foreign_state(base: str) -> dict:
    url = f"{base}/api/states/{_ENTITY}"
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            response = requests.get(url, headers=_HEADERS, timeout=5)
        except (requests.ConnectionError, requests.Timeout) as err:
            _LOGGER.debug("Foreign integration state unavailable: %s", err)
        else:
            if response.ok:
                return response.json()
            assert response.status_code == 404, response.text
        time.sleep(1)
    raise AssertionError(
        "Core did not set up the integration requiring uncalled-for 0.2.0"
    )


async def _enable_server_entry(base: str, token: str, entry_id: str) -> None:
    client = HomeAssistantWebSocketClient(base, token)
    try:
        assert await client.connect(), (
            "Could not connect to Core to enable the server entry"
        )
        await client.send_command(
            "config_entries/disable", entry_id=entry_id, disabled_by=None
        )
    finally:
        await client.disconnect()


@pytest.mark.parametrize(
    "other_first", [True, False], ids=["other-first", "embedded-first"]
)
def test_both_integrations_use_their_own_dependency(tmp_path, other_first):
    if not _docker_available():
        pytest.skip("Docker is required for the embedded integration conflict test")
    from testcontainers.core.container import DockerContainer

    _seed_config(tmp_path, server_disabled=other_first)
    _stage_other_integration(tmp_path, first=other_first)
    with (
        DockerContainer(HA_TEST_IMAGE)
        .with_exposed_ports(8123)
        .with_volume_mapping(str(tmp_path), "/config", "rw")
    ) as container:
        base = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(8123)}"
        _wait_http_ok(f"{base}/api/", headers=_HEADERS, timeout=240)
        if other_first:
            assert _foreign_state(base)["state"] == "0.2.0"
            asyncio.run(_enable_server_entry(base, TEST_TOKEN, _ENTRY_ID))
        session = _wait_for_embedded(base)
        list_tools = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        # Materialize the session store and activate its bundled hook.
        first = _parse_mcp(_mcp_post(base, list_tools, session_id=session))
        assert first and first["result"]["tools"]
        if not other_first:
            response = requests.post(
                f"{base}/api/config/config_entries/flow",
                headers=_HEADERS,
                json={"handler": _DOMAIN},
                timeout=120,
            )
            response.raise_for_status()
            assert response.json()["type"] == "create_entry", response.text
            _foreign_state(base)

        # The probe imports its annotated function only after both hooks are active.
        response = requests.post(
            f"{base}/api/services/{_DOMAIN}/check_type",
            headers=_HEADERS,
            json={},
            timeout=30,
        )
        response.raise_for_status()
        state = next(
            row
            for row in response.json()
            if row["entity_id"] == "sensor.foreign_dependency_type_check"
        )
        assert state["state"] == "enforced"
        assert state["attributes"]["installed_version"] == "0.2.0"
        assert state["attributes"]["module"] == "uncalled_for"
        assert state["attributes"]["origin"] == state["attributes"]["installed_origin"]
        assert state["attributes"]["has_call_argument"] is False

        # FastMCP requires CallArgument. A successful tools/list proves both that
        # it loaded its own copy and that the server still works after the second setup.
        result = _parse_mcp(_mcp_post(base, list_tools, session_id=session))
        assert result and result["result"]["tools"]
