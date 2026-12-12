"""Create, update and duplicate names in ``ha_config_set_helper`` (#1150).

Bug 11: passing ``name`` and ``helper_id`` together is the rename pattern; it
must update the helper, not be refused or turned into a create.

Bug 12: Core's ``<type>/create`` numbers a duplicate name (``_2``). A create
whose name an existing helper already has goes through, as in Home Assistant,
and the result says a second helper now exists, with the existing one's id.

The tool runs on the server's own client against a real ``hass`` without the
component, so the duplicate check reads Core's helper lists and config entries.
The component's check is covered in ``test_storage_helper_native_real_core.py``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools


@pytest.fixture
async def tools(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> HelperConfigTools:
    # ``config`` serves the registry and config-entry commands.
    for domain in ("config", "input_boolean"):
        assert await async_setup_component(hass, domain, {})
    return HelperConfigTools(core_client)


def _name(base: str) -> str:
    """A fresh name: Core restores a removed helper's registry entry by id."""
    return f"{base} {uuid.uuid4().hex[:8]}"


async def _stored(client: HomeAssistantClient) -> dict[str, str]:
    """Core's stored input_booleans, id to name."""
    listed = await client.send_websocket_message({"type": "input_boolean/list"})
    assert listed["success"], listed
    return {item["id"]: item["name"] for item in listed["result"]}


async def test_name_with_helper_id_renames_the_helper(
    hass: HomeAssistant, core_client: HomeAssistantClient, tools: HelperConfigTools
) -> None:
    """Bug 11: the rename pattern updates the helper it names."""
    created = await tools.ha_config_set_helper(
        helper_type="input_boolean", name=_name("Old Name"), wait=False
    )
    (helper_id,) = await _stored(core_client)
    new_name = _name("New Name")

    result = await tools.ha_config_set_helper(
        helper_type="input_boolean", name=new_name, helper_id=helper_id, wait=False
    )

    assert result["success"] is True
    assert result["action"] == "update"
    assert await _stored(core_client) == {helper_id: new_name}
    assert hass.states.async_entity_ids("input_boolean") == [created["entity_id"]]


def _says_second_beside(result: dict[str, Any], existing_id: str) -> bool:
    return any(
        f"'{existing_id}'" in w and "second one" in w
        for w in result.get("warnings", [])
    )


async def test_create_with_an_existing_name_creates_a_second_and_says_so(
    hass: HomeAssistant, core_client: HomeAssistantClient, tools: HelperConfigTools
) -> None:
    """Bug 12: Core numbers the duplicate; the caller learns which helper
    already had the name."""
    name = _name("Kitchen Light")
    await tools.ha_config_set_helper(helper_type="input_boolean", name=name, wait=False)
    (existing_id,) = await _stored(core_client)

    result = await tools.ha_config_set_helper(
        helper_type="input_boolean", name=name, wait=False
    )

    assert result["action"] == "create"
    assert _says_second_beside(result, existing_id)
    assert len(hass.states.async_entity_ids("input_boolean")) == 2


async def test_create_with_a_new_name_beside_another_helper_is_not_refused(
    hass: HomeAssistant, core_client: HomeAssistantClient, tools: HelperConfigTools
) -> None:
    await tools.ha_config_set_helper(
        helper_type="input_boolean", name=_name("Kitchen Light"), wait=False
    )

    result = await tools.ha_config_set_helper(
        helper_type="input_boolean", name=_name("Bedroom Light"), wait=False
    )

    assert result["action"] == "create"
    assert len(hass.states.async_entity_ids("input_boolean")) == 2


async def test_empty_name_is_refused_as_missing_not_as_a_duplicate(
    hass: HomeAssistant, tools: HelperConfigTools
) -> None:
    await tools.ha_config_set_helper(
        helper_type="input_boolean", name=_name("Kitchen Light"), wait=False
    )

    with pytest.raises(ToolError) as exc_info:
        await tools.ha_config_set_helper(helper_type="input_boolean", name="")

    message = str(exc_info.value)
    assert "VALIDATION_INVALID_PARAMETER" in message
    assert "already" not in message
    assert len(hass.states.async_entity_ids("input_boolean")) == 1


async def test_flow_helper_with_an_existing_title_is_created_and_says_so(
    hass: HomeAssistant, tools: HelperConfigTools
) -> None:
    title = _name("Room Temp")
    template = {"helper_type": "template", "menu_choice": "sensor", "wait": False}
    await tools.ha_config_set_helper(
        **template, config={"name": title, "state": "{{ 1 }}"}
    )
    (entry,) = hass.config_entries.async_entries("template")

    result = await tools.ha_config_set_helper(
        **template, config={"name": title, "state": "{{ 2 }}"}
    )

    assert result["action"] == "create"
    assert _says_second_beside(result, entry.entry_id)
    assert len(hass.config_entries.async_entries("template")) == 2


async def test_flow_helper_with_a_new_title_carries_no_duplicate_warning(
    hass: HomeAssistant, tools: HelperConfigTools
) -> None:
    template = {"helper_type": "template", "menu_choice": "sensor", "wait": False}
    await tools.ha_config_set_helper(
        **template, config={"name": _name("Other Sensor"), "state": "{{ 1 }}"}
    )
    title = _name("Brand New Sensor")

    result = await tools.ha_config_set_helper(
        **template, config={"name": title, "state": "{{ 2 }}"}
    )

    assert result["action"] == "create"
    assert not any("second one" in w for w in result.get("warnings", []))
    (entry,) = [
        e for e in hass.config_entries.async_entries("template") if e.title == title
    ]
    assert result["entry_id"] == entry.entry_id
