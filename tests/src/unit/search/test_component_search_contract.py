"""Contract test for the component-search seam (ha_mcp_tools/search).

The component's search and the server's ``ha_search`` shaping were written
against the same design contract but never against each other's code. Here
``ha_search`` runs on the server's own client against a real ``hass`` that
answers the component's commands (``component_core_client``), and its records
are pinned to the legacy ``ha_search`` record shapes, so a vocabulary drift on
either side (``alias`` vs ``friendly_name``, ``options`` vs ``config``, id-key
renames) fails here instead of shipping. The component's other record keys
pass through on top of them.

Legacy per-bucket record keys (the contract being pinned; see
``smart_search/_deep.py`` / ``_scenes.py`` record builders):

- automations: entity_id, friendly_name, score, match_in_name,
  match_in_config [, config]
- scripts: + script_id
- scenes: + scene_id
- helpers (collection): entity_id, helper_type, name, score, match_in_name,
  match_in_config [, config]
- helpers (flow): entry_id instead of entity_id

``config`` is present only under ``include_config=True`` (mirroring the
legacy pipeline's pop), and YAML-backed records must never carry a body.
When a requested automation or script has no saved editor definition, the
component route adds a config_hint. Scene records never carry a body.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.util.json import json_loads
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools.page_host import HostedPage
from custom_components.ha_mcp_tools.websocket_api.constants import ALL_SEARCH_TYPES
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import get_websocket_client
from ha_mcp.utils.entity_membership import normalize_member_entity_ids

from .._card_definitions_core import cd
from .._component_core import ws_result
from .._core_setup import add_test_entry, set_up_domain
from .._search_tool import _build_ha_search, _setup_visibility_disabled

AUTOMATION_KEYS = {
    "entity_id",
    "friendly_name",
    "score",
    "match_in_name",
    "match_in_config",
    # Discussion #2258: set when HA's own reference graph names this config as
    # referencing the queried entity. Emitted on EVERY config record, not only
    # graph hits, so a caller can read it without probing for the key -- the
    # component surface must carry it too or the two routes drift.
    "match_in_references",
}
SCRIPT_KEYS = AUTOMATION_KEYS | {"script_id"}
SCENE_KEYS = AUTOMATION_KEYS | {"scene_id"}
HELPER_COLLECTION_KEYS = {
    "entity_id",
    "helper_type",
    "name",
    "score",
    "match_in_name",
    "match_in_config",
    "match_in_references",
}
HELPER_FLOW_KEYS = HELPER_COLLECTION_KEYS - {"entity_id"} | {"entry_id"}
ENTITY_KEYS = {"entity_id", "friendly_name", "domain", "state", "score", "match_type"}
# The component path adds the name Core composes, which only it can ask for, and
# gives no score: Home Assistant's own searches give an order.
COMPONENT_ENTITY_KEYS = ENTITY_KEYS - {"score", "match_type"} | {"name"}
# ...and passes on the other keys of its config records.
COMPONENT_AUTOMATION_KEYS = AUTOMATION_KEYS - {"score"} | {"id"}
COMPONENT_COLLECTION_KEYS = HELPER_COLLECTION_KEYS - {"score"} | {
    "kind",
    "object_id",
}
COMPONENT_FLOW_KEYS = HELPER_FLOW_KEYS - {"score"} | {"kind"}
SECRET = "hunter2-contractmarker-secret"


@pytest.fixture
def search(
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Any]:
    """``ha_search`` served by the component on ``hass``."""
    _setup_visibility_disabled(tmp_path, monkeypatch)
    return _build_ha_search(component_core_client)


@pytest.fixture
async def marker_home(hass: HomeAssistant) -> None:
    """A home where the query 'contractmarker' hits every surface once."""
    await set_up_domain(hass, "llm", {})
    hass.states.async_set(
        "light.contractmarker_lamp", "on", {"friendly_name": "Contractmarker Lamp"}
    )
    await set_up_domain(
        hass, "input_boolean", {"contractmarker_flag": {"name": "Contractmarker Flag"}}
    )
    trigger = [{"trigger": "event", "event_type": "probe"}]
    saved = {
        "id": "auto1",
        "alias": "Contractmarker Storage Automation",
        "triggers": trigger,
        "actions": [],
    }
    await hass.async_add_executor_job(
        Path(hass.config.path("automations.yaml")).write_text, json.dumps([saved])
    )
    await set_up_domain(
        hass,
        "automation",
        [
            saved,
            {
                "alias": "Yaml Automation",
                "triggers": trigger,
                "actions": [
                    {"action": "notify.contractmarker", "data": {"message": SECRET}}
                ],
            },
        ],
    )
    await set_up_domain(
        hass,
        "script",
        {"contractmarker_script": {"alias": "Contractmarker Script", "sequence": []}},
    )
    await set_up_domain(
        hass,
        "scene",
        [
            {
                "id": "scn1",
                "name": "Contractmarker Scene",
                "entities": {"light.contractmarker_lamp": "on"},
            }
        ],
    )
    MockConfigEntry(
        domain="template",
        entry_id="entry1",
        title="Contractmarker Template Helper",
        options={"template": "{{ 1 }}"},
        data={"credential": "should-never-appear"},
    ).add_to_hass(hass)


async def _marker_search(search: Callable[..., Any], include_config: bool) -> Any:
    return await search(
        query="contractmarker",
        exact_match=True,
        include_hidden=False,
        include_config=include_config,
        limit=10,
    )


def _records(shaped: dict[str, Any], bucket: str) -> list[dict[str, Any]]:
    recs = shaped.get(bucket)
    assert isinstance(recs, list) and recs, f"expected records in {bucket}: {shaped}"
    return recs


@pytest.mark.usefixtures("marker_home")
async def test_all_surfaces_match_and_shape_to_legacy_keys(
    search: Callable[..., Any],
) -> None:
    shaped = await _marker_search(search, include_config=True)

    assert shaped["success"] is True
    for rec in _records(shaped, "entities"):
        assert set(rec) == COMPONENT_ENTITY_KEYS, f"entity record keys drifted: {rec}"
    autos = {rec["entity_id"]: rec for rec in _records(shaped, "automations")}
    assert set(autos) == {
        "automation.contractmarker_storage_automation",
        "automation.yaml_automation",
    }
    editor = autos["automation.contractmarker_storage_automation"]
    package = autos["automation.yaml_automation"]
    assert set(editor) == COMPONENT_AUTOMATION_KEYS | {"config"}
    assert set(package) == COMPONENT_AUTOMATION_KEYS | {"config", "config_hint"}
    assert "ha_config_get_yaml" in package["config_hint"]
    assert all(rec["friendly_name"] for rec in autos.values())
    for rec in _records(shaped, "scripts"):
        assert set(rec) == SCRIPT_KEYS - {"score"} | {"config", "config_hint"}, rec
        assert rec["script_id"] == "contractmarker_script"
        assert rec["config"] is None
        assert "ha_config_get_yaml" in rec["config_hint"]
    for rec in _records(shaped, "scenes"):
        assert set(rec) == SCENE_KEYS - {"score"} | {"config"}, rec
        assert rec["scene_id"] == "scn1"
        assert rec["config"] is None
    by_kind = {
        ("flow" if "entry_id" in r else "collection"): r
        for r in _records(shaped, "helpers")
    }
    assert set(by_kind["collection"]) == COMPONENT_COLLECTION_KEYS | {"config"}
    assert set(by_kind["flow"]) == COMPONENT_FLOW_KEYS | {"config"}
    assert by_kind["flow"]["config"] == {"template": "{{ 1 }}"}


@pytest.mark.usefixtures("marker_home")
async def test_a_yaml_body_is_matched_but_withheld(
    search: Callable[..., Any],
) -> None:
    shaped = await _marker_search(search, include_config=True)

    by_id = {r["entity_id"]: r for r in shaped["automations"]}
    yaml_rec = by_id["automation.yaml_automation"]
    assert (yaml_rec["match_in_config"], yaml_rec["config"]) == (True, None)
    assert SECRET not in repr(shaped)
    storage = by_id["automation.contractmarker_storage_automation"]["config"]
    assert (storage["id"], storage["alias"]) == (
        "auto1",
        "Contractmarker Storage Automation",
    )


@pytest.mark.usefixtures("marker_home")
async def test_without_include_config_no_record_carries_a_config_key(
    search: Callable[..., Any],
) -> None:
    """Mirrors the legacy pipeline's include_config pop; entry.data never
    surfaces, with or without include_config."""
    shaped = await _marker_search(search, include_config=False)

    for bucket in ("automations", "scripts", "scenes", "helpers"):
        for rec in _records(shaped, bucket):
            assert "config" not in rec, f"{bucket} record leaked config key: {rec}"
            assert "config_hint" not in rec
    assert "should-never-appear" not in repr(shaped)


@pytest.mark.usefixtures("marker_home")
async def test_the_envelope_has_the_legacy_keys(search: Callable[..., Any]) -> None:
    shaped = await _marker_search(search, include_config=False)

    for key in (
        "success",
        "query",
        "entities",
        "automations",
        "scripts",
        "scenes",
        "helpers",
        "entity_total_matches",
        "config_total_matches",
        "count",
        "offset",
        "limit",
        "has_more",
        "next_offset",
    ):
        assert key in shaped, f"envelope key missing: {key}"


async def test_every_public_search_type_but_dashboards_is_served_by_the_component(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    search: Callable[..., Any],
) -> None:
    """#2008: a type the server accepts but the component does not serve would
    route its whole call to legacy in silence. ``dashboard`` is served by the
    dashboards leg alongside the command (#2289)."""
    with pytest.raises(ToolError, match="Valid types") as refused:
        await search(query="x", search_types=["frobnicate"])
    message = str(refused.value)
    listed = message[message.index("Valid types: ") + len("Valid types: ") :]
    valid = set(ast.literal_eval(listed[: listed.index("]") + 1]))
    ws = await get_websocket_client(
        url=component_core_client.base_url,
        token=component_core_client.token,
        verify_ssl=False,
    )

    assert valid - {"dashboard"} == set(ALL_SEARCH_TYPES) - {"entity"}
    for search_type in sorted(valid - {"dashboard"}):
        with patch.object(ws, "send_command", wraps=ws.send_command) as send:
            await search(query="x", search_types=[search_type])
        assert "ha_mcp_tools/search" in [c.args[0] for c in send.call_args_list], (
            search_type
        )


# --- entity records ----------------------------------------------------------------
@pytest.fixture
def enrich_marker(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    area_registry: ar.AreaRegistry,
    floor_registry: fr.FloorRegistry,
    label_registry: lr.LabelRegistry,
) -> Callable[[Any], None]:
    """``light.enrichmarker`` in the Office upstairs, labeled, with an alias;
    the returned setter gives its state the ``group_entities`` it is passed
    (``None``: none)."""
    upstairs = floor_registry.async_create("Upstairs")
    office = area_registry.async_create("Office", floor_id=upstairs.floor_id)
    label = label_registry.async_create("Favorites")
    entry = entity_registry.async_get_or_create(
        "light", "test", "enrichmarker", suggested_object_id="enrichmarker"
    )
    entity_registry.async_update_entity(
        entry.entity_id, aliases=["desk"], area_id=office.id, labels={label.label_id}
    )

    def set_members(members: Any) -> None:
        attributes: dict[str, Any] = {"friendly_name": "Enrichmarker"}
        if members is not None:
            attributes["group_entities"] = members
        hass.states.async_set("light.enrichmarker", "on", attributes)

    set_members(["light.two", "light.one"])
    return set_members


async def _entity(search: Callable[..., Any], **kwargs: Any) -> Any:
    shaped = await search(query="enrichmarker", exact_match=True, **kwargs)
    return shaped["entities"][0]


@pytest.mark.usefixtures("enrich_marker")
async def test_the_default_entity_record_is_the_base_keys_plus_the_name(
    search: Callable[..., Any],
) -> None:
    """Even though the component record already carries the enrichment join."""
    assert set(await _entity(search)) == COMPONENT_ENTITY_KEYS


@pytest.fixture
def sensor_on_a_device(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    area_registry: ar.AreaRegistry,
    floor_registry: fr.FloorRegistry,
) -> None:
    """``sensor.enrichmarker`` on a child device in the Garage downstairs whose
    parent is in the Office upstairs."""
    upstairs = floor_registry.async_create("Upstairs")
    ground = floor_registry.async_create("Ground")
    office = area_registry.async_create("Office", floor_id=upstairs.floor_id)
    garage = area_registry.async_create("Garage", floor_id=ground.floor_id)
    config_entry = add_test_entry(hass)
    parent = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("test", "parent")}
    )
    device_registry.async_update_device(parent.id, area_id=office.id)
    child = device_registry.async_get_or_create_child(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "child")},
        parent_device_id=parent.id,
    )
    device_registry.async_update_child_device(child.id, area_id=garage.id)
    entity_registry.async_get_or_create(
        "sensor",
        "test",
        "enrichmarker",
        suggested_object_id="enrichmarker",
        device_id=child.id,
    )
    hass.states.async_set(
        "sensor.enrichmarker", "on", {"friendly_name": "Enrichmarker"}
    )


@pytest.mark.usefixtures("sensor_on_a_device")
async def test_a_child_devices_own_area_finds_its_entity(
    search: Callable[..., Any],
) -> None:
    """The child's direct area wins over its parent's, exactly as Core does."""
    record = await _entity(
        search, area_filter="Garage", result_fields=["entity_id", "area_id"]
    )

    # The entity itself has no area; Core's record says so.
    assert record == {"entity_id": "sensor.enrichmarker", "area_id": None}


@pytest.mark.parametrize(
    ("members", "expected"),
    [
        (
            ["light.two", "light.one"],
            {"is_group": True, "member_entity_ids": ["light.two", "light.one"]},
        ),
        # A leaf says is_group=False; absence is not rewritten to null.
        (None, {"is_group": False}),
        # An explicitly empty collection remains distinguishable from a leaf.
        ([], {"is_group": True, "member_entity_ids": []}),
    ],
    ids=["group", "leaf", "empty-group"],
)
async def test_membership_fields_are_opt_in_and_explicit(
    search: Callable[..., Any],
    enrich_marker: Callable[[Any], None],
    members: Any,
    expected: dict[str, Any],
) -> None:
    enrich_marker(members)

    default = await _entity(search)
    requested = await _entity(
        search, result_fields=["entity_id", "is_group", "member_entity_ids"]
    )

    assert "is_group" not in default
    assert requested == {"entity_id": "light.enrichmarker", **expected}


@pytest.mark.usefixtures("enrich_marker")
async def test_member_ids_never_lose_the_group_discriminator(
    search: Callable[..., Any],
) -> None:
    is_group = await _entity(search, result_fields=["entity_id", "is_group"])
    members = await _entity(search, result_fields=["entity_id", "member_entity_ids"])

    assert is_group == {"entity_id": "light.enrichmarker", "is_group": True}
    assert members == {
        "entity_id": "light.enrichmarker",
        "is_group": True,
        "member_entity_ids": ["light.two", "light.one"],
    }


_MEMBERSHIP_CASES = [
    (
        {
            "group_entities": ["light.two", "light.one", "light.two"],
            "entity_id": ["light.legacy"],
        },
        ["light.one", "light.two"],
    ),
    ({"entity_id": ("light.two", "light.one")}, ["light.one", "light.two"]),
    ({"group_entities": [], "entity_id": ["light.legacy"]}, []),
    ({"entity_id": "light.reference"}, None),
    ({"entity_id": b"light.reference"}, None),
    ({"entity_id": bytearray(b"light.reference")}, None),
    ({"group_entities": {"light.member": True}}, None),
    (
        {"group_entities": frozenset({"light.two", "light.one"})},
        ["light.one", "light.two"],
    ),
    ({"entity_id": ["light.Not_Valid"]}, None),
    ({"entity_id": ["light.not-valid"]}, None),
    ({"entity_id": ["light.lämp"]}, None),
    ({"group_entities": ["light.valid", "not-an-entity"]}, None),
    # Malformed modern data is rejected before the legacy fallback.
    (
        {
            "group_entities": ["light.valid", "not-an-entity"],
            "entity_id": ["light.legacy"],
        },
        ["light.legacy"],
    ),
    (
        {"group_entities": ["light.modern"], "entity_id": ["light.legacy"]},
        ["light.modern"],
    ),
    (
        {"group_entities": ["light.group", "light.member"]},
        ["light.group", "light.member"],
    ),
    ({"group_members": ["light.not_supported"]}, None),
]


@pytest.mark.parametrize(("attributes", "expected"), _MEMBERSHIP_CASES)
def test_the_servers_membership_normalizer(
    hass: HomeAssistant, attributes: dict[str, Any], expected: list[str] | None
) -> None:
    hass.states.async_set("light.marker", "on", attributes)
    state = hass.states.get("light.marker")
    assert state is not None

    assert normalize_member_entity_ids(state.attributes) == expected


@pytest.mark.parametrize(
    ("attributes", "capabilities", "expected"),
    [
        (
            {"group_entities": ["light.two", "light.one"], "entity_id": ["light.old"]},
            None,
            ["light.two", "light.one"],
        ),
        ({"entity_id": ("light.two", "light.one")}, None, ["light.two", "light.one"]),
        ({"group_entities": []}, None, []),
        ({"entity_id": "light.reference"}, None, None),
        ({}, {"group_entities": ["light.one"]}, ["light.one"]),
        ({}, None, None),
        # Core sends the frontend no state that has no JSON form.
        ({"entity_id": b"light.reference"}, None, None),
    ],
)
async def test_the_component_gives_the_members_the_frontend_lists(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
    attributes: dict[str, Any],
    capabilities: dict[str, Any] | None,
    expected: list[str] | None,
) -> None:
    entity_registry.async_get_or_create(
        "light",
        "test",
        "marker",
        suggested_object_id="marker",
        original_name="Membership marker",
        capabilities=capabilities,
    )
    hass.states.async_set(
        "light.marker", "on", {"friendly_name": "Membership marker", **attributes}
    )

    result = await ws_result(
        component_ws,
        "ha_mcp_tools/search",
        query="membership marker",
        search_types=["entity"],
        result_fields=["is_group", "member_entity_ids"],
    )

    (record,) = result["entities"]
    assert record.get("member_entity_ids") == expected
    assert record["is_group"] is (expected is not None)


_GROUP_SOURCE = "src/data/group.ts"
_MEMBERS_JS = r"""
// The rule for a group's members: of what its module exports, the one that reads
// them from a registry entry before the state.
function __members(p) {
  var rule = __export(p.module, function (rule) {
    return String(rule({ attributes: { entity_id: ['a.b'] } },
      { capabilities: { group_entities: ['c.d'] } })) === 'c.d' && rule({ attributes: {} }) === undefined;
  });
  return p.items.map(function (item) {
    var ids = rule(item[0], item[1]);
    return ids === undefined ? null : ids;
  });
}
"""


async def test_a_groups_members_are_those_the_frontend_reads(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    search_definitions: cd.CardDefinitions,
    entity_registry: er.EntityRegistry,
) -> None:
    """Core keeps the members and the component reads them there; the frontend's
    own rule for them, on the same states and registry entries, agrees."""
    kept = entity_registry.async_get_or_create(
        "light", "test", "kept", capabilities={"group_entities": ["light.one"]}
    )
    hass.states.async_set(kept.entity_id, "on", {"entity_id": ["light.old"]})
    hass.states.async_set(
        "light.modern", "on", {"group_entities": [], "entity_id": ["light.old"]}
    )
    hass.states.async_set("group.legacy", "on", {"entity_id": ["light.a", "light.b"]})
    hass.states.async_set("light.single", "on", {"entity_id": "light.reference"})
    hass.states.async_set("light.leaf", "on")
    states = sorted(hass.states.async_all(), key=lambda state: state.entity_id)
    items = [
        [
            json_loads(state.as_dict_json),
            {
                "capabilities": getattr(
                    entity_registry.async_get(state.entity_id), "capabilities", None
                )
            },
        ]
        for state in states
    ]

    def read() -> list[list[str] | None]:
        page = HostedPage(search_definitions, _GROUP_SOURCE)
        try:
            page.load(_MEMBERS_JS)
            found: list[list[str] | None] = page.call(
                "__members", {"module": page.module(_GROUP_SOURCE), "items": items}
            )
            return found
        finally:
            page.close()

    shown = dict(
        zip(
            (state.entity_id for state in states),
            await hass.async_add_executor_job(read),
            strict=True,
        )
    )
    assert shown[kept.entity_id] == ["light.one"]
    assert shown["light.leaf"] is None
    for entity_id, members in shown.items():
        result = await ws_result(
            component_ws,
            "ha_mcp_tools/search",
            query=entity_id,
            search_types=["entity"],
            result_fields=["is_group", "member_entity_ids"],
        )
        (record,) = result["entities"]
        assert record.get("member_entity_ids") == members, entity_id
        assert record["is_group"] is (members is not None), entity_id


@pytest.mark.parametrize(
    ("visibility", "include_hidden", "shown"),
    [
        ({"deny_entity_ids": ["light.denied"]}, True, False),
        (None, False, False),
        (None, True, True),
    ],
    ids=["visibility-denied", "registry-hidden", "hidden-included"],
)
async def test_a_group_withholds_members_it_may_not_show(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
    visibility: dict[str, Any] | None,
    include_hidden: bool,
    shown: bool,
) -> None:
    """Member ids honor both hard visibility and include_hidden=False."""
    for object_id in ("membership_group", "visible", "denied"):
        entity_registry.async_get_or_create(
            "light", "test", object_id, suggested_object_id=object_id
        )
    entity_registry.async_update_entity(
        "light.denied", hidden_by=er.RegistryEntryHider.USER
    )
    hass.states.async_set(
        "light.membership_group",
        "on",
        {
            "friendly_name": "Membership marker",
            "group_entities": ["light.visible", "light.denied"],
        },
    )
    extra = {"visibility": visibility} if visibility else {}

    result = await ws_result(
        component_ws,
        "ha_mcp_tools/search",
        query="membership marker",
        search_types=["entity"],
        include_hidden=include_hidden,
        result_fields=["is_group", "member_entity_ids"],
        **extra,
    )

    (record,) = result["entities"]
    assert record["is_group"] is True
    assert ("member_entity_ids" in record) is shown
