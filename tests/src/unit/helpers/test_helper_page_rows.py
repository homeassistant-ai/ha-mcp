"""``ha_mcp_tools/helper_page_rows``: the helpers Settings > Helpers lists, by
the installed frontend's own code, on real Core."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import MockHAClientWebSocket

from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._component_core import ws_result


@pytest.fixture(autouse=True)
def _fresh_frontend(fresh_card_state: None) -> None:
    """Each test builds the installed frontend afresh."""


async def test_the_page_lists_stored_yaml_and_config_entry_helpers(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """A stored helper is editable, a YAML one is not, and a config entry's
    entity is editable through its entry."""
    for domain in ("config", "llm"):
        assert await async_setup_component(hass, domain, {})
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"yaml_flag": {"name": "YAML Flag"}}}
    )
    assert await async_setup_component(
        hass,
        "template",
        {"template": [{"sensor": [{"name": "Yaml Sensor", "state": "{{ 3 }}"}]}]},
    )
    entry = MockConfigEntry(
        domain="template",
        title="Entered",
        options={"template_type": "sensor", "name": "Entered", "state": "{{ 2 }}"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    stored = await ws_result(component_ws, "input_boolean/create", name="Stored Flag")

    result: dict[str, Any] = await ws_result(
        component_ws, "ha_mcp_tools/helper_page_rows"
    )

    rows = {r["entity_id"]: r for r in result["rows"]}
    assert rows["input_boolean.yaml_flag"]["editable"] is False
    assert rows["sensor.yaml_sensor"]["editable"] is False
    assert rows["sensor.entered"]["editable"] is True
    assert rows["sensor.entered"]["config_entry"] is True
    assert rows[f"input_boolean.{stored['id']}"]["editable"] is True
    assert rows["sensor.yaml_sensor"]["type"] == "template"
