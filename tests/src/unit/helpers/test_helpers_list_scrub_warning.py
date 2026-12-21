"""ha_config_list_helpers shows what it does not pass on: a custom helper
integration's options (withheld), and a degraded secret scrub.

The listing runs on the server's client against a real ``hass`` with the
component's commands. An unreadable ``secrets.yaml`` is a real file in the
test's own config directory, and a custom helper integration is a real
``manifest.json`` Core's loader finds.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools

from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._core_setup import install_custom_helper, write_secrets
from .._routing_core import setup_every_simple_type

# The helper listing runs the installed frontend's Helpers page code.
pytestmark = pytest.mark.usefixtures("fresh_card_state")

_CUSTOM = "my_helper"


@pytest.fixture
def custom_helper_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enable_custom_integrations: None
) -> None:
    """A custom helper integration installed where Core's loader looks."""
    install_custom_helper(tmp_path, monkeypatch, _CUSTOM)


@pytest.fixture
async def tools(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> AsyncIterator[HelperConfigTools]:
    """Every storage helper set up, and one template helper to list."""
    # ``config`` serves the registry commands and Core's helper flow list.
    assert await async_setup_component(hass, "config", {})
    await setup_every_simple_type(hass)
    MockConfigEntry(
        domain="template",
        title="Probe",
        options={"name": "Probe", "template_type": "sensor", "state": "{{ 1 }}"},
    ).add_to_hass(hass)
    yield HelperConfigTools(component_core_client)
    await hass.async_block_till_done()


def _write_secrets(hass: HomeAssistant, world: str) -> None:
    body = {"unreadable": "key: [unclosed\n", "readable": "key: value\n"}.get(world)
    if body is not None:
        write_secrets(hass, body)


def _scrub_warnings(response: dict[str, object]) -> list[str]:
    warnings = response.get("warnings") or []
    assert isinstance(warnings, list)
    return [w for w in warnings if "secrets.yaml" in str(w)]


@pytest.mark.parametrize(
    ("helper_type", "world", "warned"),
    [
        ("template", "unreadable", True),
        ("template", "readable", False),
        ("input_boolean", "unreadable", False),
    ],
)
async def test_single_type_listing_warns_when_the_flow_helper_read_degraded(
    hass: HomeAssistant,
    tools: HelperConfigTools,
    helper_type: str,
    world: str,
    warned: bool,
) -> None:
    """An unreadable secrets.yaml left a flow helper's options unscrubbed; a
    storage helper's body carries no secret."""
    _write_secrets(hass, world)
    response = await tools.ha_config_list_helpers(helper_type=helper_type)

    assert bool(_scrub_warnings(response)) is warned
    if helper_type == "template":
        assert [h["title"] for h in response["helpers"]] == ["Probe"]


@pytest.mark.parametrize("world", ["unreadable", "readable"])
async def test_all_types_listing_warns_when_the_flow_helper_read_degraded(
    hass: HomeAssistant, tools: HelperConfigTools, world: str
) -> None:
    _write_secrets(hass, world)
    response = await tools.ha_config_list_helpers(helper_type="all")

    assert bool(_scrub_warnings(response)) is (world == "unreadable")
    assert "template" in {h["helper_type"] for h in response["helpers"]}


@pytest.mark.usefixtures("custom_helper_integration")
@pytest.mark.parametrize("helper_type", ["all", _CUSTOM])
async def test_a_custom_helper_is_marked_as_withheld_not_empty(
    hass: HomeAssistant, tools: HelperConfigTools, helper_type: str
) -> None:
    """An agent must be able to tell withheld options from a helper without any."""
    entry = MockConfigEntry(domain=_CUSTOM, title="Mine", options={"token": "x"})
    entry.add_to_hass(hass)

    response = await tools.ha_config_list_helpers(helper_type=helper_type)

    if helper_type == "all":
        by_type = {h["helper_type"]: h for h in response["helpers"]}
        custom = by_type[_CUSTOM]
        assert "options_withheld" not in by_type["template"]
        assert by_type["template"]["options"]["state"] == "{{ 1 }}"
    else:
        (custom,) = response["helpers"]
    assert custom["entry_id"] == entry.entry_id
    assert custom["options_withheld"] == "custom_integration"
    assert "options" not in custom
