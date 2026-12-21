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
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.visibility.model import VisibilityConfig

from .._command_faults import remove_commands
from .._component_frames import older_component
from .._search_tool import _visibility, search_tools_on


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

    grouped = await page(registry_type="all")
    first = grouped["registry_matches"]["area"]
    rest = (await page(registry_type="area", offset=first["next_offset"]))[
        "registry_matches"
    ]["area"]

    assert grouped["has_more"]
    assert [hit["id"] for hit in grouped["registry_matches"]["entity"]["results"]] == [
        "sensor.sleeping_room"
    ]
    names = [hit["name"] for hit in first["results"] + rest["results"]]
    assert sorted(names) == [f"Bedroom {index}" for index in range(6)]
    assert "next_offset" not in rest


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
    assert [hit["id"] for hit in (await matches(True))["entity"]["results"]] == [
        "sensor.spare"
    ]


async def test_an_unknown_name_search_type_lists_the_types_home_assistant_has(
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = await _refusal(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="kitchen",
        registry_type="room",
    )

    assert refusal["parameter"] == "registry_type"
    assert "area" in refusal["error"]["message"]


async def test_name_search_refuses_the_other_search_options(
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = await _refusal(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="kitchen",
        registry_type="all",
        limit=5,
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
        assert [row["entry_id"] for row in result["config_entries"]] == [entry.entry_id]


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
        "only input_* helpers" in warning and COMPONENT_INSTALL_HINT in warning
        for warning in result["warnings"]
    )


async def test_without_the_component_a_definition_search_says_it_may_miss_bodies(
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the component reads the editor's saved automation and script bodies."""
    result = await _search(
        core_client, tmp_path, monkeypatch, query="kitchen", include_config=True
    )

    assert any(
        "definition searches may be incomplete" in warning
        for warning in result["warnings"]
    )


@pytest.mark.legacy_component_fallback
@pytest.mark.parametrize("outdated", [True, False], ids=["outdated", "fails"])
async def test_a_definition_search_the_component_did_not_serve_says_so(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outdated: bool,
) -> None:
    """An installed component that did not search leaves the bodies unsearched
    too; only one of another version is told to update."""
    if outdated:
        older_component(monkeypatch)
    else:
        remove_commands(hass, "ha_mcp_tools/search")

    result = await _search(
        component_core_client,
        tmp_path,
        monkeypatch,
        query="kitchen",
        include_config=True,
        search_types=["automation"],
    )

    (note,) = [
        warning
        for warning in result.get("warnings", [])
        if "definition searches may be incomplete" in warning
    ]
    assert ("Update it" in note) is outdated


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
