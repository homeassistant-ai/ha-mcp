"""``ha_config_list_helpers`` lists Home Assistant's own answers whole.

A storage type is Core's ``{helper_type}/list``, each item as Core sent it, with
the entity-registry row Core keys by the item's id beside it as ``entity``
(read through the component's ``registry_lookup``). A flow type is Core's
config-entry rows (the component's ``config_entries``) with the registry rows
of each entry beside as ``entities``. ``helper_type="all"`` takes its storage
types from Core's ``integration/descriptions`` plus person, tag and zone, and
needs the component, like a flow type. Without the component a storage type is
Core's list as served, with a warning.

The server's own client runs on a real ``hass``. Helpers are created through
Core's own commands, flow helpers are ``MockConfigEntry`` rows, and Core and the
component answer every command. A spy on the pooled socket records what the
tool sent.
"""

from __future__ import annotations

import uuid
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools import websocket_api as component_commands
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.tools_config_helpers import HelperConfigTools
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._assist_pipeline_core import core_result
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._client_spies import sent_commands
from .._command_faults import before_handling
from .._routing_core import (
    held_command,
    list_helpers,
    pooled_socket,
    sent_types,
    setup_every_simple_type,
    setup_storage_booleans,
)
from .._tool_errors import error_body

# The helper listing runs the installed frontend's Helpers page code.
pytestmark = pytest.mark.usefixtures("fresh_card_state")


CONFIG_ENTRIES = "ha_mcp_tools/config_entries"
HELPERS_LIST = "ha_mcp_tools/helpers_list"
REGISTRY_LOOKUP = "ha_mcp_tools/registry_lookup"


class Renamed(NamedTuple):
    storage_id: str
    entity_id: str
    old_name: str
    new_name: str


@pytest.fixture
async def core(hass: HomeAssistant, core_client: HomeAssistantClient) -> None:
    """Core's registry API and storage input_booleans, without the component."""
    await setup_storage_booleans(hass)


@pytest.fixture
async def client(
    core: None, component_core_client: HomeAssistantClient
) -> HomeAssistantClient:
    return component_core_client


async def _renamed_boolean(hass: HomeAssistant, client: HomeAssistantClient) -> Renamed:
    """An input_boolean created as one name whose entity was renamed since."""
    suffix = uuid.uuid4().hex[:8]
    old_name, new_name = f"Old Name {suffix}", f"New Name {suffix}"
    created = await client.send_websocket_message(
        {"type": "input_boolean/create", "name": old_name, "icon": "mdi:flash"}
    )
    storage_id = created["result"]["id"]
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "input_boolean", "input_boolean", storage_id
    )
    assert entity_id is not None
    registry.async_update_entity(entity_id, name=new_name)
    await hass.async_block_till_done()
    return Renamed(storage_id, entity_id, old_name, new_name)


def _template_helper(hass: HomeAssistant) -> tuple[MockConfigEntry, str]:
    """A template sensor helper: its config entry and its entity's id."""
    entry = MockConfigEntry(
        domain="template", title="Templated", options={"state": "{{ 1 + 1 }}"}
    )
    entry.add_to_hass(hass)
    entity = er.async_get(hass).async_get_or_create(
        "sensor", "template", f"templated_{entry.entry_id}", config_entry=entry
    )
    er.async_get(hass).async_update_entity(entity.entity_id, name="Templated Sensor")
    return entry, entity.entity_id


def _registry_row(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    """Core's own row for ``entity_id``, as ``config/entity_registry/list`` sends it."""
    entry = er.async_get(hass).async_get(entity_id)
    assert entry is not None
    return dict(entry.as_partial_dict)


async def _rejected(client: HomeAssistantClient, **kwargs: Any) -> dict[str, Any]:
    with pytest.raises(ToolError) as exc:
        await list_helpers(client, **kwargs)
    return error_body(exc)


def _without(record: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k not in keys}


# --- storage types: Core's items with the registry row beside --------------------


async def test_a_storage_item_is_cores_item_with_its_registry_row_beside(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """Every key Core sends stays as sent; a rename shows in the registry row,
    not in place of Core's stored name."""
    renamed = await _renamed_boolean(hass, client)
    (core_item,) = await core_result(client, type="input_boolean/list")
    socket = await pooled_socket(client)

    with sent_commands(socket) as sent:
        resp = await list_helpers(client, helper_type="input_boolean")

    (record,) = resp["helpers"]
    assert _without(record, "entity") == core_item
    assert record["name"] == renamed.old_name
    assert record["entity"] == _registry_row(hass, renamed.entity_id)
    assert record["entity"]["name"] == renamed.new_name
    types = sent_types(sent)
    assert types.count("input_boolean/list") == 1
    assert HELPERS_LIST not in types
    assert "warnings" not in resp


async def test_a_renamed_zone_keeps_its_storage_id_beside_its_new_entity_id(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """The registry row is found by Core's own key, the storage id, so an
    entity_id changed since creation still joins."""
    assert await async_setup_component(hass, "zone", {})
    created = await client.send_websocket_message(
        {
            "type": "zone/create",
            "name": f"Office {uuid.uuid4().hex[:8]}",
            "latitude": 52.0,
            "longitude": 4.0,
            "radius": 100,
        }
    )
    storage_id = created["result"]["id"]
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("zone", "zone", storage_id)
    assert entity_id is not None
    registry.async_update_entity(
        entity_id, new_entity_id=f"zone.workplace_{storage_id}"
    )
    await hass.async_block_till_done()

    resp = await list_helpers(client, helper_type="zone")

    (record,) = resp["helpers"]
    assert record["id"] == storage_id
    assert record["entity"]["entity_id"] == f"zone.workplace_{storage_id}"


async def test_persons_are_listed_from_both_groups_of_cores_answer(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """person/list answers ``{"storage": [...], "config": [...]}``: each person
    is a record of its own, marked with its group as ``source``."""
    assert await async_setup_component(
        hass, "person", {"person": [{"id": "bob", "name": "Bob"}]}
    )
    created = await client.send_websocket_message(
        {"type": "person/create", "name": "Alice"}
    )
    alice = created["result"]["id"]
    answer = await core_result(client, type="person/list")

    resp = await list_helpers(client, helper_type="person")

    by_id = {h["id"]: h for h in resp["helpers"]}
    assert set(by_id) == {alice, "bob"}
    assert _without(by_id[alice], "entity", "source") == answer["storage"][0]
    assert _without(by_id["bob"], "entity", "source") == answer["config"][0]
    assert (by_id[alice]["source"], by_id["bob"]["source"]) == ("storage", "config")
    assert by_id[alice]["entity"]["unique_id"] == alice
    assert by_id["bob"]["entity"]["unique_id"] == "bob"
    assert (resp["count"], resp["total_count"]) == (2, 2)


async def test_a_tag_carries_the_name_core_gives_it(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    assert await async_setup_component(hass, "tag", {})
    await client.send_websocket_message({"type": "tag/create", "tag_id": "tag-42"})
    (core_item,) = await core_result(client, type="tag/list")

    resp = await list_helpers(client, helper_type="tag")

    (record,) = resp["helpers"]
    assert _without(record, "entity") == core_item
    assert record["entity"]["unique_id"] == "tag-42"


async def test_an_entry_of_another_platform_with_the_same_id_is_not_joined(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """The helper's own registry entry is gone and a sensor's entry carries
    its storage id as unique_id: the helper has no registry row."""
    renamed = await _renamed_boolean(hass, client)
    registry = er.async_get(hass)
    registry.async_remove(renamed.entity_id)
    registry.async_get_or_create("sensor", "template", renamed.storage_id)
    await hass.async_block_till_done()

    resp = await list_helpers(client, helper_type="input_boolean")

    (record,) = resp["helpers"]
    assert record["id"] == renamed.storage_id
    assert record["entity"] is None


async def test_a_flow_helper_never_shows_in_a_storage_type_listing(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    renamed = await _renamed_boolean(hass, client)
    _template_helper(hass)

    resp = await list_helpers(client, helper_type="input_boolean")

    assert [h["id"] for h in resp["helpers"]] == [renamed.storage_id]


async def test_yaml_helpers_are_listed_not_editable_as_the_helpers_page_does(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A helper configured in YAML has no stored item or config entry; it is
    listed by its state, ``editable: false``, under its own type and in "all".
    The stored item and the config entry's entity are not listed twice."""
    client = component_core_client
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"yaml_flag": {"name": "YAML Flag"}}}
    )
    assert await async_setup_component(
        hass,
        "template",
        {"template": [{"sensor": [{"name": "Yaml Sensor", "state": "{{ 3 }}"}]}]},
    )
    await hass.async_block_till_done()
    renamed = await _renamed_boolean(hass, client)
    entry, entry_entity = _template_helper(hass)
    yaml_flag = {
        "entity_id": "input_boolean.yaml_flag",
        "name": "YAML Flag",
        "editable": False,
    }
    yaml_sensor = {
        "entity_id": "sensor.yaml_sensor",
        "name": "Yaml Sensor",
        "editable": False,
    }

    booleans = await list_helpers(client, helper_type="input_boolean")
    templates = await list_helpers(client, helper_type="template")
    every = await list_helpers(client, helper_type="all")

    assert booleans["helpers"][0]["entity"]["entity_id"] == renamed.entity_id
    assert booleans["helpers"][1:] == [yaml_flag]
    assert templates["helpers"][0]["entry_id"] == entry.entry_id
    assert templates["helpers"][1:] == [yaml_sensor]
    yaml_rows = [h for h in every["helpers"] if h.get("editable") is False]
    assert yaml_rows == [
        {**yaml_flag, "helper_type": "input_boolean"},
        {**yaml_sensor, "helper_type": "template"},
    ]
    assert entry_entity not in {h["entity_id"] for h in yaml_rows}


@pytest.mark.legacy_component_fallback
async def test_a_config_entry_entity_is_not_listed_as_yaml_without_its_rows(
    hass: HomeAssistant, client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the fallback on and registry_lookup refused, the flow records have
    no entity rows: their entities are not taken for YAML helpers."""
    assert await async_setup_component(hass, "config", {})
    entry = MockConfigEntry(
        domain="template",
        title="Entered",
        options={"template_type": "sensor", "name": "Entered", "state": "{{ 2 }}"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.entered") is not None
    monkeypatch.delitem(hass.data["websocket_api"], REGISTRY_LOOKUP)

    resp = await list_helpers(client, helper_type="template")

    assert [h.get("entry_id") for h in resp["helpers"]] == [entry.entry_id]


async def _entered_template(hass: HomeAssistant) -> MockConfigEntry:
    """A template sensor helper Core set up from its config entry, with Core's
    flow tools (``config`` and ``llm``)."""
    for domain in ("config", "llm"):
        assert await async_setup_component(hass, domain, {})
    entry = MockConfigEntry(
        domain="template",
        title="Entered",
        options={"template_type": "sensor", "name": "Entered", "state": "{{ 2 }}"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_a_flow_helper_is_named_by_its_entity_id_as_the_list_shows_it(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """describe and set take a flow helper by the entity_id of one of its
    entities, as remove does, and reach its config entry."""
    entry = await _entered_template(hass)
    tools = HelperConfigTools(component_core_client)

    described = await tools.ha_config_list_helpers(
        "template", describe=True, helper_id="sensor.entered"
    )
    updated = await tools.ha_config_set_helper(
        helper_type="template", helper_id="sensor.entered", config={"state": "{{ 3 }}"}
    )

    assert described["source"] == "options_flow"
    assert updated["entry_id"] == entry.entry_id
    assert entry.options["state"] == "{{ 3 }}"


async def test_a_flow_helper_set_by_entity_id_takes_its_entrys_write_guard(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A write by the helper's entity_id takes the same restore write guard as
    one by its config entry id."""
    from ha_mcp import backup_manager as bm

    entry = await _entered_template(hass)
    guard = bm.BackupManager.config_entry_write_guard
    with patch.object(
        bm.BackupManager, "config_entry_write_guard", autospec=True, side_effect=guard
    ) as taken:
        await HelperConfigTools(component_core_client).ha_config_set_helper(
            helper_type="template",
            helper_id="sensor.entered",
            config={"state": "{{ 5 }}"},
        )

    assert [c.args[1] for c in taken.call_args_list] == [entry.entry_id]


def _snapshots_of(folder: Any, entry_id: str) -> list[dict[str, Any]]:
    return [
        yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in folder.glob(f"helper_utility_meter.{entry_id}.*.yaml")
    ]


async def test_a_flow_helper_set_by_a_secondary_entity_is_snapshotted_first(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Any
) -> None:
    """A utility meter set through one of its tariff sensors is snapshotted
    under its config entry before the write, as when set by entry id."""
    from ha_mcp import backup_manager as bm
    from ha_mcp.config import get_global_settings

    for domain in ("config", "llm"):
        assert await async_setup_component(hass, domain, {})
    entry = MockConfigEntry(
        domain="utility_meter",
        title="Meter",
        options={
            "name": "Meter",
            "source": "sensor.energy",
            "cycle": "daily",
            "offset": 0,
            "tariffs": ["peak", "offpeak"],
            "net_consumption": False,
            "delta_values": False,
            "periodically_resetting": True,
            "always_available": False,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    secondary = "sensor.meter_offpeak"
    assert hass.states.get(secondary) is not None
    captured: list[tuple[str, str]] = []
    snapshot = bm.BackupManager.maybe_snapshot

    async def record(self: Any, domain: str, entity_id: str, **kw: Any) -> Any:
        captured.append((domain, entity_id))
        return await snapshot(self, domain, entity_id, **kw)

    with (
        patch.object(get_global_settings(), "enable_auto_backup", True),
        patch.object(get_global_settings(), "auto_backup_dir", str(tmp_path)),
        patch.object(bm.BackupManager, "maybe_snapshot", record),
    ):
        await HelperConfigTools(component_core_client).ha_config_set_helper(
            helper_type="utility_meter",
            helper_id=secondary,
            config={"periodically_resetting": False},
        )

    assert ("helper_utility_meter", entry.entry_id) in captured, captured
    # Saved under the entry, holding the option as it was before the write.
    (saved,) = _snapshots_of(tmp_path, entry.entry_id)
    assert saved["config"]["options"]["periodically_resetting"] is True
    assert entry.options["periodically_resetting"] is False


async def test_set_and_remove_answer_a_yaml_helper_as_the_list_shows_it(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A helper configured in YAML, listed with editable: false: set and
    remove give Home Assistant's own answer, with the list's hint beside it,
    for a storage and a flow type."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"yaml_flag": {"name": "YAML Flag"}}}
    )
    assert await async_setup_component(
        hass,
        "template",
        {"template": [{"sensor": [{"name": "Yaml Sensor", "state": "{{ 3 }}"}]}]},
    )
    await hass.async_block_till_done()
    client = component_core_client
    calls = [
        HelperConfigTools(client).ha_config_set_helper(
            helper_type="input_boolean",
            helper_id="input_boolean.yaml_flag",
            config={"icon": "mdi:flag"},
        ),
        HelperConfigTools(client).ha_config_set_helper(
            helper_type="template",
            helper_id="sensor.yaml_sensor",
            config={"state": "{{ 4 }}"},
        ),
        IntegrationTools(client).ha_remove_helpers_integrations(
            target="input_boolean.yaml_flag", helper_type="input_boolean", confirm=True
        ),
        IntegrationTools(client).ha_remove_helpers_integrations(
            target="sensor.yaml_sensor", helper_type="template", confirm=True
        ),
    ]

    for call in calls:
        with pytest.raises(ToolError) as exc:
            await call
        body = error_body(exc)
        assert any(
            "editable: false" in hint for hint in body["error"]["suggestions"]
        ), body


def _rows_fail(msg: dict[str, Any]) -> None:
    raise HomeAssistantError("helper page rows failed")


async def test_a_failed_hint_read_keeps_the_lookups_own_answer(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The YAML hint is read only to annotate an answer: when that read fails,
    the set still answers with the lookup's own error, without the hint."""
    for domain in ("config", "llm"):
        assert await async_setup_component(hass, domain, {})
    assert await async_setup_component(
        hass,
        "template",
        {"template": [{"sensor": [{"name": "Yaml Sensor", "state": "{{ 3 }}"}]}]},
    )
    await hass.async_block_till_done()

    with (
        before_handling(hass, "ha_mcp_tools/helper_page_rows", _rows_fail),
        pytest.raises(ToolError) as exc,
    ):
        await HelperConfigTools(component_core_client).ha_config_set_helper(
            helper_type="template",
            helper_id="sensor.yaml_sensor",
            config={"state": "{{ 4 }}"},
        )

    body = error_body(exc)
    assert body["error"]["code"] == "RESOURCE_NOT_FOUND", body
    assert not any("editable: false" in s for s in body["error"]["suggestions"])


async def test_without_the_component_cores_list_is_served_as_sent(
    hass: HomeAssistant, core: None, core_client: HomeAssistantClient
) -> None:
    await _renamed_boolean(hass, core_client)
    core_items = await core_result(core_client, type="input_boolean/list")
    socket = await pooled_socket(core_client)

    with sent_commands(socket) as sent:
        resp = await list_helpers(core_client, helper_type="input_boolean")

    assert resp["helpers"] == core_items
    assert REGISTRY_LOOKUP not in sent_types(sent)
    (warning,) = resp["warnings"]
    assert "'entity'" in warning
    assert COMPONENT_INSTALL_HINT in warning


async def test_an_empty_storage_list_reads_no_registry(
    client: HomeAssistantClient,
) -> None:
    socket = await pooled_socket(client)

    with sent_commands(socket) as sent:
        resp = await list_helpers(client, helper_type="input_boolean")

    assert (resp["helpers"], resp["count"]) == ([], 0)
    assert REGISTRY_LOOKUP not in sent_types(sent)
    assert "warnings" not in resp


async def test_a_component_without_the_registry_keys_is_outdated(
    hass: HomeAssistant, client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server needs every capability of its release: an older component is
    the update error, never Core's list without the registry rows."""
    await _renamed_boolean(hass, client)
    advertised = [
        c for c in component_commands.CAPABILITIES if c != "registry_lookup_keys"
    ]
    monkeypatch.setattr(component_commands, "CAPABILITIES", advertised)

    body = await _rejected(client, helper_type="input_boolean")

    assert body["error"]["code"] == "COMPONENT_OUTDATED"


async def test_a_refused_registry_lookup_is_cores_error(
    hass: HomeAssistant, client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _renamed_boolean(hass, client)
    monkeypatch.delitem(hass.data["websocket_api"], REGISTRY_LOOKUP)

    body = await _rejected(client, helper_type="input_boolean")

    assert body["ha_error_code"] == "unknown_command"


async def test_a_timed_out_registry_lookup_is_an_error(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    await _renamed_boolean(hass, client)

    async with held_command(hass, client, REGISTRY_LOOKUP):
        body = await _rejected(client, helper_type="input_boolean")

    assert body["error"]["code"] == "CONNECTION_TIMEOUT"


async def test_a_dead_socket_is_a_structured_connection_error(
    client: HomeAssistantClient,
) -> None:
    with patch.object(
        client,
        "run_ws_command",
        AsyncMock(side_effect=HomeAssistantConnectionError("socket down")),
    ):
        body = await _rejected(client, helper_type="input_boolean")

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert body["helper_type"] == "input_boolean"


# --- flow types: Core's config-entry rows ------------------------------------------


async def test_a_flow_helper_is_cores_entry_row_with_options_and_entities(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    entry, entity_id = _template_helper(hass)
    (core_row,) = await core_result(
        client, type="config_entries/get", domain="template"
    )
    socket = await pooled_socket(client)

    with sent_commands(socket) as sent:
        resp = await list_helpers(client, helper_type="template")

    (record,) = resp["helpers"]
    assert {k: record[k] for k in core_row} == core_row
    assert record["entry_id"] == entry.entry_id
    assert record["options"] == {"state": "{{ 1 + 1 }}"}
    assert record["entities"] == [_registry_row(hass, entity_id)]
    types = sent_types(sent)
    assert HELPERS_LIST not in types
    assert "template/list" not in types


async def test_a_disabled_flow_helper_says_so(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """Core's own fields come through, the ones a hand-picked record dropped."""
    entry = MockConfigEntry(
        domain="template",
        title="Off",
        options={"state": "{{ 0 }}"},
        disabled_by=ConfigEntryDisabler.USER,
    )
    entry.add_to_hass(hass)

    resp = await list_helpers(client, helper_type="template")

    (record,) = resp["helpers"]
    assert (record["entry_id"], record["disabled_by"]) == (entry.entry_id, "user")
    assert record["entities"] == []


async def test_each_flow_helper_carries_its_own_entities(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    first, first_entity = _template_helper(hass)
    second, second_entity = _template_helper(hass)

    resp = await list_helpers(client, helper_type="template")

    by_entry = {h["entry_id"]: h["entities"] for h in resp["helpers"]}
    assert by_entry == {
        first.entry_id: [_registry_row(hass, first_entity)],
        second.entry_id: [_registry_row(hass, second_entity)],
    }


async def test_a_flow_type_lists_only_its_own_helper_entries(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """Another helper type's entry and a non-helper integration's entry stay out."""
    entry, _ = _template_helper(hass)
    MockConfigEntry(domain="derivative", title="Rate", options={}).add_to_hass(hass)
    MockConfigEntry(domain="met", title="Weather").add_to_hass(hass)

    resp = await list_helpers(client, helper_type="template")

    assert [h["entry_id"] for h in resp["helpers"]] == [entry.entry_id]


@pytest.mark.legacy_component_fallback
async def test_flow_helpers_without_a_registry_answer_say_so(
    hass: HomeAssistant, client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the setting on, a refused registry read leaves ``entities`` out with
    a warning, never an empty list that reads as "no entities"."""
    _template_helper(hass)
    monkeypatch.delitem(hass.data["websocket_api"], REGISTRY_LOOKUP)

    resp = await list_helpers(client, helper_type="template")

    (record,) = resp["helpers"]
    assert "entities" not in record
    (warning,) = resp["warnings"]
    assert "'entities'" in warning
    assert COMPONENT_INSTALL_HINT not in warning


async def test_a_flow_type_without_the_component_is_an_error(
    hass: HomeAssistant, core: None, core_client: HomeAssistantClient
) -> None:
    _template_helper(hass)

    body = await _rejected(core_client, helper_type="template")

    assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert "flow-based" in body["error"]["message"]


async def test_a_flow_type_whose_entry_read_is_refused_is_an_error(
    hass: HomeAssistant, client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _template_helper(hass)
    monkeypatch.delitem(hass.data["websocket_api"], CONFIG_ENTRIES)

    body = await _rejected(client, helper_type="template")

    assert body["ha_error_code"] == "unknown_command"


# --- helper_type="all" -----------------------------------------------------------


async def test_all_types_lists_every_helper_with_its_type(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """Storage types are the collections the component reads from Core, with
    person, tag and zone; ``manual``, a helper without a collection, is not
    asked for a list."""
    await setup_every_simple_type(hass)
    assert await async_setup_component(hass, "zone", {})
    renamed = await _renamed_boolean(hass, client)
    entry, _ = _template_helper(hass)
    MockConfigEntry(domain="met", title="Weather").add_to_hass(hass)
    await client.send_websocket_message({"type": "person/create", "name": "Alice"})
    await client.send_websocket_message({"type": "tag/create", "tag_id": "tag-42"})
    zone = await core_result(
        client, type="zone/create", name="Office", latitude=52.0, longitude=4.0
    )
    socket = await pooled_socket(client)

    with sent_commands(socket) as sent:
        resp = await list_helpers(client, helper_type="all")

    by_type = {h["helper_type"]: h for h in resp["helpers"]}
    assert set(by_type) == {"input_boolean", "template", "person", "tag", "zone"}
    assert by_type["input_boolean"]["id"] == renamed.storage_id
    assert by_type["input_boolean"]["entity"]["entity_id"] == renamed.entity_id
    assert by_type["template"]["entry_id"] == entry.entry_id
    assert by_type["template"]["options"] == {"state": "{{ 1 + 1 }}"}
    assert by_type["person"]["source"] == "storage"
    assert by_type["tag"]["id"] == "tag-42"
    assert by_type["zone"]["id"] == zone["id"]
    assert (resp["helper_type"], resp["count"]) == ("all", 5)
    assert "warnings" not in resp
    types = sent_types(sent)
    assert "manual/list" not in types
    assert HELPERS_LIST not in types


async def test_all_types_passes_on_a_refusal_other_than_a_missing_type(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """A refusal of a ``<type>/list`` is the listing's error, naming the
    refused type."""

    def refuse(msg: dict[str, Any]) -> None:
        raise HomeAssistantError("store unreadable")

    with before_handling(hass, "input_boolean/list", refuse):
        body = await _rejected(client, helper_type="all")

    assert body["ha_error_code"] == "home_assistant_error"
    assert body["helper_type"] == "input_boolean"
    assert "store unreadable" in body["error"]["message"]


async def test_all_types_with_unreadable_helper_page_rows_is_an_error(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    with before_handling(hass, "ha_mcp_tools/helper_page_rows", _rows_fail):
        body = await _rejected(client, helper_type="all")

    assert body["component_path"] == "ha_mcp_tools/helper_page_rows"
    assert "helper page rows failed" in body["error"]["message"]


async def test_all_types_without_the_component_is_an_error(
    hass: HomeAssistant, core: None, core_client: HomeAssistantClient
) -> None:
    await setup_every_simple_type(hass)
    socket = await pooled_socket(core_client)

    with sent_commands(socket) as sent:
        body = await _rejected(core_client, helper_type="all")

    assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert not [t for t in sent_types(sent) if t.endswith("/list")]
