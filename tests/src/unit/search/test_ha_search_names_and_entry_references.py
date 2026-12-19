"""``ha_search``'s native name mode, integration-entry references and disabled
entities, through the tool on a real ``hass``.

``component_core_client`` is an install with the ha_mcp_tools component,
``core_client`` one without it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.visibility.model import VisibilityConfig
from ha_mcp.visibility.persistence import VISIBILITY_FILENAME

from .._search_tool import _visibility, search_tools_on


@pytest.fixture
async def core_name_search(hass: HomeAssistant) -> None:
    """Core's LLM API with its ``search__search`` tool, which the component's
    manifest loads."""
    for domain in ("llm", "search"):
        assert await async_setup_component(hass, domain, {})


async def _search(
    client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    **params: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = await search_tools_on(
        client, tmp_path, monkeypatch
    ).ha_search(**params)
    return result


async def _refusal(
    client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    **params: Any,
) -> dict[str, Any]:
    with pytest.raises(ToolError) as excinfo:
        await _search(client, tmp_path, monkeypatch, **params)
    payload: dict[str, Any] = json.loads(str(excinfo.value))
    return payload


# Core can leave a heartbeat timer on the socket it closed after refusing auth.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_name_search_reports_a_rejected_token(
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = HomeAssistantClient(
        base_url=core_client.base_url, token="not-a-token", verify_ssl=False
    )
    try:
        body = await _refusal(
            client, tmp_path, monkeypatch, query="bed", registry_type="area"
        )
        assert body["error"]["code"] == "AUTH_INVALID_TOKEN"
    finally:
        await client.close()


@pytest.mark.usefixtures("core_name_search")
async def test_name_search_pages_every_match_of_a_type(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for index in range(6):
        area_registry.async_create(f"Bedroom {index}", aliases={"Sleeping room"})
    hass.states.async_set(
        "sensor.sleeping_room", "21", {"friendly_name": "Sleeping room"}
    )

    async def page(**params: Any) -> dict[str, Any]:
        return await _search(
            component_core_client,
            tmp_path,
            monkeypatch,
            query="Sleeping room",
            **params,
        )

    grouped = (await page(registry_type="all"))["registry_matches"]
    first = grouped["area"]
    rest = (await page(registry_type="area", offset=first["next_offset"]))[
        "registry_matches"
    ]["area"]

    assert "instructions" in grouped
    assert list(grouped["entity"]["results"]) == ["sensor.sleeping_room"]
    names = [*first["results"].values(), *rest["results"].values()]
    assert sorted(names) == [f"Bedroom {index}" for index in range(6)]
    assert "next_offset" not in rest


@pytest.mark.usefixtures("core_name_search")
async def test_name_search_lists_a_disabled_entity_only_when_asked(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity_registry.async_get_or_create(
        "sensor",
        "test",
        "spare",
        suggested_object_id="spare",
        original_name="Spare probe",
        disabled_by=er.RegistryEntryDisabler.USER,
    )

    async def matches(include_disabled: bool) -> dict[str, Any]:
        result = await _search(
            component_core_client,
            tmp_path,
            monkeypatch,
            query="spare probe",
            registry_type="entity",
            include_disabled=include_disabled,
        )
        found: dict[str, Any] = result["registry_matches"]
        return found

    assert await matches(False) == {}
    assert list((await matches(True))["entity"]["results"]) == ["sensor.spare"]


@pytest.mark.usefixtures("core_name_search")
@pytest.mark.parametrize(
    ("registry_type", "offset", "core_says"),
    [("room", 0, "'area'"), ("all", 5, "type")],
)
async def test_home_assistant_refuses_a_name_search_it_cannot_run(
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry_type: str,
    offset: int,
    core_says: str,
) -> None:
    """An unknown type, or a next page without a type, is refused with
    Home Assistant's own text."""
    refusal = await _refusal(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="kitchen",
        registry_type=registry_type,
        offset=offset,
    )

    assert refusal["error"]["code"] == "VALIDATION_FAILED"
    assert core_says in refusal["error"]["message"]
    assert core_says in str(refusal["core_error"])


@pytest.mark.parametrize("option", [{"limit": 5}, {"disabled_by": "user"}])
async def test_name_search_refuses_the_other_search_options(
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: dict[str, Any],
) -> None:
    refusal = await _refusal(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="kitchen",
        registry_type="all",
        **option,
    )

    assert refusal["parameter"] == "registry_type"


@pytest.mark.parametrize("registry_type", ["entity", "all"])
async def test_name_search_cannot_reveal_entities_a_visibility_filter_hides(
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry_type: str,
) -> None:
    _visibility(
        tmp_path,
        monkeypatch,
        VisibilityConfig(
            enabled=True, exclude_categories=[], deny_entity_ids=["sensor.hidden"]
        ),
    )

    tools = SearchTools(
        component_core_client, SmartSearchTools(client=component_core_client)
    )
    with pytest.raises(ToolError) as excinfo:
        await tools.ha_search(query="hidden", registry_type=registry_type)

    assert json.loads(str(excinfo.value))["error"]["code"] == "CONFIG_INVALID"


async def test_an_entity_id_search_finds_the_entry_with_or_without_search_types(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = MockConfigEntry(domain="test", options={"target": "zone.home"})
    entry.add_to_hass(hass)

    for params in (
        {"query": "ZONE.HOME"},
        {"query": "zone.home", "search_types": ["config_entry"]},
    ):
        result = await _search(component_core_client, tmp_path, monkeypatch, **params)
        assert "config_entry" in result["search_types"]
        assert result["config_entries"] == [
            {
                "domain": "test",
                "entry_id": entry.entry_id,
                "title": entry.title,
                "match_in_config": True,
                "score": 100,
            }
        ]


def _settings_unsearched(result: dict[str, Any]) -> bool:
    return any(
        "integration settings were not searched" in warning
        for warning in result.get("warnings", [])
    )


async def test_without_the_component_an_entity_id_search_is_partial(
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Integration settings may name the entity, and nothing searched them."""
    result = await _search(core_client, tmp_path, monkeypatch, query="zone.home")

    assert result["partial"]
    assert _settings_unsearched(result)


async def test_without_the_component_free_text_is_not_said_to_miss_settings(
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settings are searched for an entity ID only, even with the component."""
    result = await _search(core_client, tmp_path, monkeypatch, query="Mr. Smith")

    assert not _settings_unsearched(result)


async def test_without_the_component_a_helper_search_points_at_it(
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _search(core_client, tmp_path, monkeypatch, query="kitchen")

    assert any(
        "only storage helpers" in warning and COMPONENT_INSTALL_HINT in warning
        for warning in result["warnings"]
    )


async def test_without_the_component_disabled_entities_are_reported_unsearched(
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _search(
        core_client, tmp_path, monkeypatch, query="kitchen", include_disabled=True
    )

    assert result["partial"]
    assert "disabled registry entries were not searched" in result["partial_reason"]


async def test_a_disabled_entity_comes_back_marked_when_asked(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity_registry.async_get_or_create(
        "sensor",
        "test",
        "spare",
        suggested_object_id="spare",
        original_name="Spare probe",
        disabled_by=er.RegistryEntryDisabler.USER,
    )

    async def found(**params: Any) -> list[dict[str, Any]]:
        result = await _search(
            component_core_client, tmp_path, monkeypatch, query="sensor.spare", **params
        )
        entities: list[dict[str, Any]] = result["entities"]
        return entities

    assert await found() == []
    (hit,) = await found(include_disabled=True)
    assert (hit["entity_id"], hit["disabled_by"]) == ("sensor.spare", "user")


def _spare(
    entity_registry: er.EntityRegistry,
    object_id: str,
    disabled_by: er.RegistryEntryDisabler | None,
) -> er.RegistryEntry:
    return entity_registry.async_get_or_create(
        "sensor",
        "test",
        object_id,
        suggested_object_id=object_id,
        original_name=f"Spare {object_id}",
        disabled_by=disabled_by,
        # Values for fields that only extended_dict has, so the field test sees them.
        capabilities={"state_class": "measurement"},
        original_device_class="timestamp",
        original_icon="mdi:probe",
    )


async def test_every_registry_field_of_a_disabled_entity_comes_back_when_asked(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _spare(entity_registry, "spare", er.RegistryEntryDisabler.USER)
    entry = entity_registry.async_update_entity("sensor.spare", device_class="date")
    # The record Core's config/entity_registry/get returns.
    record = dict(entry.extended_dict)
    # options holds a lock's code; name, labels and aliases are ha_search's own keys.
    for withheld in ("options", "name", "labels", "aliases"):
        del record[withheld]

    result = await _search(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="sensor.spare",
        include_disabled=True,
        result_fields=list(record),
    )

    assert result["entities"] == [json.loads(json.dumps(record))]
    assert not [w for w in result.get("warnings", []) if "were not returned" in w]


async def test_an_entity_without_a_registry_entry_has_no_registry_fields(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A state alone has no registry record, so its fields are left out, not null."""
    # The component reads the field names from a registry entry; it needs one.
    _spare(entity_registry, "spare", None)
    hass.states.async_set("sensor.loose", "1", {"friendly_name": "Loose"})

    result = await _search(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="sensor.loose",
        result_fields=["entity_id", "platform"],
    )

    assert result["entities"] == [{"entity_id": "sensor.loose"}]


async def test_disabled_by_keeps_only_that_reason_before_the_count(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _spare(entity_registry, "spare_user", er.RegistryEntryDisabler.USER)
    _spare(entity_registry, "spare_integration", er.RegistryEntryDisabler.INTEGRATION)
    _spare(entity_registry, "spare_enabled", None)

    result = await _search(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="spare",
        disabled_by="user",
        limit=1,
    )

    assert [hit["entity_id"] for hit in result["entities"]] == ["sensor.spare_user"]
    assert result["entity_total_matches"] == 1


async def test_disabled_by_reads_the_registry_while_the_state_is_still_there(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disabled entity whose state Core has not removed yet keeps its reason."""
    _spare(entity_registry, "spare", er.RegistryEntryDisabler.USER)
    hass.states.async_set("sensor.spare", "1")

    result = await _search(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="spare",
        disabled_by="user",
    )

    assert [hit["entity_id"] for hit in result["entities"]] == ["sensor.spare"]


@pytest.mark.parametrize(
    ("params", "named"),
    [
        ({"result_fields": ["entity_id", "options"]}, "options"),
        ({"disabled_by": "nobody"}, "integration"),
    ],
)
async def test_home_assistant_refuses_a_registry_field_or_reason_it_lacks(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    params: dict[str, Any],
    named: str,
) -> None:
    _spare(entity_registry, "spare", None)

    refusal = await _refusal(
        component_core_client, tmp_path, monkeypatch, query="spare", **params
    )

    assert refusal["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert named in refusal["error"]["message"]


async def test_without_the_component_disabled_by_is_refused(
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = await _refusal(
        core_client, tmp_path, monkeypatch, query="spare", disabled_by="user"
    )

    assert refusal["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert "disabled_by was not applied" in refusal["error"]["message"]


def _component_skipped(
    client: HomeAssistantClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SearchTools:
    """ha_search with the component installed but its search not taken: the
    visibility config cannot be loaded, so the filter runs on the legacy path."""
    tools = search_tools_on(client, tmp_path, monkeypatch)
    (tmp_path / VISIBILITY_FILENAME).write_text("{ not valid json", encoding="utf-8")
    return tools


async def test_registry_fields_the_component_did_not_return_are_reported(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _spare(entity_registry, "spare", None)
    tools = _component_skipped(component_core_client, tmp_path, monkeypatch)

    result = await tools.ha_search(
        query="sensor.spare", result_fields=["entity_id", "platform"]
    )

    assert result["partial"] is True
    assert any("platform" in warning for warning in result["warnings"])


async def test_with_the_component_disabled_by_is_refused_as_not_applied(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _spare(entity_registry, "spare", er.RegistryEntryDisabler.USER)
    tools = _component_skipped(component_core_client, tmp_path, monkeypatch)

    with pytest.raises(ToolError) as excinfo:
        await tools.ha_search(query="spare", disabled_by="user")
    refusal = json.loads(str(excinfo.value))

    assert refusal["error"]["code"] == "CONFIG_INVALID"
    assert "visibility config could not be loaded" in refusal["error"]["message"]
    assert "disabled_by was not applied" in refusal["error"]["message"]


@pytest.mark.legacy_component_fallback
async def test_disabled_by_is_refused_when_the_component_search_fails(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the fallback on, the legacy path would answer a failed component
    search, and it cannot filter by disabled_by."""
    _spare(entity_registry, "spare", er.RegistryEntryDisabler.USER)

    def _fails(*args: Any, **kwargs: Any) -> None:
        raise HomeAssistantError("boom")

    monkeypatch.setattr(
        "custom_components.ha_mcp_tools.websocket_api.search.search_entities",
        _fails,
    )

    refusal = await _refusal(
        component_core_client, tmp_path, monkeypatch, query="spare", disabled_by="user"
    )

    assert refusal["error"]["code"] == "COMPONENT_COMMAND_FAILED"
    assert "disabled_by was not applied" in refusal["error"]["message"]


async def test_disabled_by_filters_nothing_in_a_search_without_entities(
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search pinned to dashboards searches no entity, so neither disabled_by
    nor a registry field is reported as unapplied."""
    _spare(entity_registry, "spare", er.RegistryEntryDisabler.USER)

    result = await _search(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="spare",
        search_types=["dashboard"],
        disabled_by="user",
        result_fields=["entity_id", "platform"],
    )

    assert result["entities"] == []
    assert not [
        w for w in result.get("warnings", []) if "disabled_by" in w or "platform" in w
    ]


async def test_an_unknown_disabled_by_is_not_refused_in_a_search_without_entities(
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An automation search the component serves searches no entity either, so
    it does not refuse a reason it cannot apply, as on the legacy path."""
    result = await _search(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="spare",
        search_types=["automation"],
        disabled_by="nobody",
    )

    assert result["entities"] == []
