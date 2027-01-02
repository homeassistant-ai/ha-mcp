"""``ha_config_set_helper``'s ``action`` picks create or update (#1150).

Without ``action`` a ``helper_id`` means update, so a rename (``name`` plus
``helper_id``) updates. ``action='create'`` refuses a ``helper_id`` and
``action='update'`` requires one. A ``helper_id`` no helper has, passed with a
``name``, suggests creating instead.

The tool runs on the server's client against a real ``hass`` storing Core's
input_booleans.
"""

from __future__ import annotations

from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp import config
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools

from .._backup_core import backup_settings as backup_settings
from .._helper_tool_core import create_item, fresh_name, set_up, stored_item
from .._template_helper_core import create_template_sensor
from .._tool_errors import rejected_call_body


@pytest.fixture(autouse=True)
async def input_booleans(hass: HomeAssistant) -> None:
    await set_up(hass, "input_boolean")


def _set(client: HomeAssistantClient, **kwargs: Any) -> Awaitable[dict[str, Any]]:
    return HelperConfigTools(client).ha_config_set_helper(
        helper_type="input_boolean", **kwargs
    )


async def _refusal(client: HomeAssistantClient, **kwargs: Any) -> dict[str, Any]:
    error: dict[str, Any] = (await rejected_call_body(_set(client, **kwargs)))["error"]
    return error


async def _stored(client: HomeAssistantClient) -> list[dict[str, Any]]:
    listed = await client.run_ws_command({"type": "input_boolean/list"})
    items: list[dict[str, Any]] = listed
    return items


async def _existing(
    client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> tuple[str, str]:
    """A stored input_boolean: its storage id and its entity_id."""
    item_id = await create_item(client, "input_boolean", {})
    entity_id = entity_registry.async_get_entity_id(
        "input_boolean", "input_boolean", item_id
    )
    assert entity_id is not None
    return item_id, entity_id


def _snapshots(settings: config.Settings) -> list[Path]:
    return list(Path(settings.auto_backup_dir).rglob("*.yaml"))


def _hints(error: dict[str, Any]) -> str:
    return " ".join([error["message"], *error.get("suggestions", [])])


@pytest.mark.parametrize("action", [None, "create"], ids=["implicit", "explicit"])
async def test_a_name_alone_creates_a_helper(
    core_client: HomeAssistantClient, action: str | None
) -> None:
    name = fresh_name()

    result = await _set(core_client, name=name, action=action)

    assert result["action"] == "create"
    stored = await stored_item(core_client, "input_boolean", result["data"]["id"])
    assert stored["name"] == name


@pytest.mark.parametrize("action", [None, "update"], ids=["implicit", "explicit"])
async def test_a_rename_updates_the_helper_instead_of_creating_one(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    action: str | None,
) -> None:
    """A rename passes both ``name`` and ``helper_id``; it must not add a helper."""
    item_id, entity_id = await _existing(core_client, entity_registry)
    new_name = fresh_name()

    result = await _set(core_client, name=new_name, helper_id=entity_id, action=action)

    assert result["action"] == "update"
    assert [(i["id"], i["name"]) for i in await _stored(core_client)] == [
        (item_id, new_name)
    ]


async def test_create_with_a_helper_id_is_refused_without_writing(
    core_client: HomeAssistantClient, entity_registry: er.EntityRegistry
) -> None:
    """The caller cannot mean both, so neither a new helper nor a rename lands."""
    _, entity_id = await _existing(core_client, entity_registry)
    before = await _stored(core_client)

    error = await _refusal(
        core_client, name=fresh_name(), helper_id=entity_id, action="create"
    )

    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "contradictory" in error["message"]
    assert "Omit helper_id" in _hints(error)
    assert "action='update'" in _hints(error)
    assert await _stored(core_client) == before


async def test_update_without_a_helper_id_is_refused_without_creating(
    core_client: HomeAssistantClient,
) -> None:
    error = await _refusal(core_client, name=fresh_name(), action="update")

    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "helper_id" in error["message"]
    assert "action='create'" in _hints(error)
    assert await _stored(core_client) == []


@pytest.mark.parametrize(
    ("helper_id", "action"),
    [("input_boolean.nonexistent_typo", None), ("nonexistent_typo", "update")],
    ids=["entity_id", "bare_id_explicit_update"],
)
async def test_a_misspelled_helper_id_with_a_name_suggests_creating_it(
    core_client: HomeAssistantClient, helper_id: str, action: str | None
) -> None:
    """The caller may have meant a new helper of that name; nothing is created."""
    error = await _refusal(
        core_client, name="Brand New Helper", helper_id=helper_id, action=action
    )

    assert error["code"] == "ENTITY_NOT_FOUND"
    assert "nonexistent_typo" in str(error)
    assert "omit helper_id" in _hints(error)
    assert "Brand New Helper" in _hints(error)
    assert await _stored(core_client) == []


@pytest.mark.parametrize(
    "helper_id", ["nonexistent_typo", "input_boolean.nonexistent_typo"]
)
async def test_a_misspelled_helper_id_without_a_name_does_not_suggest_creating(
    core_client: HomeAssistantClient, helper_id: str
) -> None:
    """With no name there is no helper to suggest creating."""
    error = await _refusal(core_client, helper_id=helper_id)

    assert error["code"] == "ENTITY_NOT_FOUND"
    assert "nonexistent_typo" in str(error)
    assert "If you meant to create" not in _hints(error)


@pytest.mark.parametrize("action", [None, "create"], ids=["implicit", "explicit"])
async def test_a_blank_name_on_create_is_refused_by_core(
    core_client: HomeAssistantClient, action: str | None
) -> None:
    """Core's input_boolean schema refuses an empty name, and its refusal is
    what the caller gets, not a discriminator error, whichever way create is
    chosen."""
    error = await _refusal(core_client, name="", action=action)

    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    # Core's answer to the create, naming the field its schema refused.
    assert error["message"].startswith("Failed to create helper:")
    assert "name" in error["message"]
    assert await _stored(core_client) == []


async def test_a_flow_helper_named_by_entry_id_is_not_created_a_second_time(
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    backup_settings: config.Settings,
) -> None:
    """The create reply and the helper list call a flow helper's id entry_id. An
    update that names it so used to run the create flow. The refused call leaves
    no snapshot either."""
    entry = await create_template_sensor(hass, "before")
    template = {"helper_type": "template", "config": {"state": "{{ 'after' }}"}}
    tool = HelperConfigTools(flow_step_client).ha_config_set_helper

    refused = (await rejected_call_body(tool(entry_id=entry.entry_id, **template)))[
        "error"
    ]

    assert (
        refused["message"] == "entry_id applies only to helper_type='config_subentry'."
    )
    assert "helper_id" in refused["suggestions"][0]
    assert hass.config_entries.async_entries("template") == [entry]
    assert hass.config_entries.flow.async_progress() == []
    assert _snapshots(backup_settings) == []

    await tool(helper_id=entry.entry_id, **template)

    assert entry.options["state"] == "{{ 'after' }}"
    assert len(_snapshots(backup_settings)) == 1


async def test_a_storage_helper_names_every_parameter_it_cannot_use_at_once(
    core_client: HomeAssistantClient,
) -> None:
    """Those of a config subentry and those of a helper flow, in one answer."""
    misplaced = ["entry_id", "subentry_id", "subentry_type", "flow_id", "menu_choice"]

    body = await rejected_call_body(
        _set(core_client, name=fresh_name(), **dict.fromkeys(misplaced, "abc123"))
    )

    assert body["inapplicable_params"] == misplaced
    assert await _stored(core_client) == []


async def test_an_unknown_helper_type_is_named_before_the_ids_it_cannot_use(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """helper_id would not help the caller: there is no such helper."""
    assert await async_setup_component(hass, "config", {})

    error = (
        await rejected_call_body(
            HelperConfigTools(core_client).ha_config_set_helper(
                helper_type="mqtt", entry_id="abc123"
            )
        )
    )["error"]

    assert error["message"].startswith("Unknown helper_type")


async def test_blank_ids_of_a_config_subentry_do_not_block_a_create(
    core_client: HomeAssistantClient,
) -> None:
    """Some clients send every optional parameter, the unused ones empty."""
    result = await _set(
        core_client, name=fresh_name(), entry_id="", subentry_type="", subentry_id=""
    )

    assert result["action"] == "create"
