"""Routing of ``ha_search`` under the ``search_visibility`` capability.

An active entity-visibility filter used to force the legacy path (a plain
``search`` component filters nothing, so it would leak hidden entities). A
component that advertises ``search_visibility`` takes the serialized hide config
as its ``visibility`` param and excludes hidden entities itself:

- filter active + ``search_visibility``: the component, sent ``visibility`` with
  the nine hide dimensions and nothing else (an older component's strict schema
  rejects an unknown key);
- filter active + ``search_visibility_allowlist_authorization``: ``visibility``
  also carries ``allowlist_authorization: True``, on the capability alone;
- filter active + only ``search``: the legacy path;
- filter inactive: the component, without the param;
- an unloadable config: the component without the param, with the warning
  the legacy path gives (both fail open);
- the component's search failing, unknown or unreachable: the legacy path, which
  applies the filter itself.

The server's own client runs on a real ``hass`` with the component's commands;
an older component is the current one with fewer capabilities. Core answers
the component's search and the legacy reads. A spy on the pooled socket records
the request the server sent; one on the REST state read records the legacy path.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.tools import component_api
from ha_mcp.tools.search import component as search_component
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.visibility import resolver
from ha_mcp.visibility.model import VisibilityConfig
from ha_mcp.visibility.persistence import VISIBILITY_FILENAME, save_visibility_config

from .._client_spies import sent_commands
from .._command_faults import dropped_on
from .._deep_search_core import automation, load_automations
from .._routing_core import invalidations, pooled_socket, sent_frames

SEARCH = "ha_mcp_tools/search"
ALLOWLIST_AUTH = "search_visibility_allowlist_authorization"
ENFORCE = "search_visibility_enforce"
# The nine hide dimensions of ``VisibilityConfig.to_wire``.
_WIRE_KEYS = {
    "exclude_categories",
    "exclude_hidden",
    "deny_entity_ids",
    "exclude_areas",
    "exclude_labels",
    "allow_entity_ids",
    "allow_areas",
    "allow_labels",
    "respect_assist_exposure",
}


class Searched(NamedTuple):
    response: dict[str, Any]
    frames: list[dict[str, Any]]
    legacy_reads: int


@pytest.fixture
async def core(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core's registry API, two kitchen entities, and the server's data dir."""
    assert await async_setup_component(hass, "config", {})
    hass.states.async_set("light.kitchen", "on", {"friendly_name": "Kitchen Light"})
    hass.states.async_set(
        "sensor.kitchen_temp", "21", {"friendly_name": "Kitchen Temperature"}
    )
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)


@pytest.fixture
async def client(
    core: None, component_core_client: HomeAssistantClient
) -> HomeAssistantClient:
    return component_core_client


def _deny_kitchen_light(tmp_path: Path) -> None:
    save_visibility_config(
        tmp_path,
        VisibilityConfig(
            enabled=True, exclude_categories=[], deny_entity_ids=["light.kitchen"]
        ),
    )


def _allow_kitchen_temp(tmp_path: Path) -> None:
    save_visibility_config(
        tmp_path,
        VisibilityConfig(
            enabled=True,
            exclude_categories=["diagnostic"],
            allow_entity_ids=["sensor.kitchen_temp"],
        ),
    )


@contextmanager
def _legacy_reads(client: HomeAssistantClient) -> Iterator[AsyncMock]:
    with patch.object(client, "get_states", AsyncMock(wraps=client.get_states)) as spy:
        yield spy


async def _search(client: HomeAssistantClient) -> Searched:
    socket = await pooled_socket(client)
    with sent_commands(socket) as sent, _legacy_reads(client) as legacy:
        response: dict[str, Any] = await SearchTools(
            client, SmartSearchTools(client=client)
        ).ha_search(query="kitchen")
    return Searched(response, sent_frames(sent, SEARCH), legacy.await_count)


def _entity_ids(response: dict[str, Any]) -> set[str]:
    return {e["entity_id"] for e in response["entities"]}


def _legacy_warning(response: dict[str, Any]) -> bool:
    return any("served via legacy path" in w for w in response.get("warnings", []))


async def test_an_active_filter_rides_the_component_request_with_the_capability(
    tmp_path: Path, client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exactly the nine hide dimensions and ``allowlist_authorization``: no
    ``enabled`` or ``version``."""
    _deny_kitchen_light(tmp_path)

    searched = await _search(client)

    assert searched.response["success"] is True
    assert searched.legacy_reads == 0
    (frame,) = searched.frames
    visibility = frame["visibility"]
    assert set(visibility) == _WIRE_KEYS | {"allowlist_authorization"}
    assert visibility["deny_entity_ids"] == ["light.kitchen"]
    assert visibility["exclude_categories"] == []


def _enforce_denying_kitchen_light(tmp_path: Path) -> None:
    save_visibility_config(
        tmp_path,
        VisibilityConfig(
            enabled=True,
            enforce=True,
            exclude_categories=[],
            deny_entity_ids=["light.kitchen"],
        ),
    )


async def test_enforce_mode_rides_the_component_request_with_its_flag(
    tmp_path: Path, client: HomeAssistantClient
) -> None:
    """On the flag the component omits the configs naming a hidden entity."""
    _enforce_denying_kitchen_light(tmp_path)

    searched = await _search(client)

    (frame,) = searched.frames
    assert frame["visibility"]["enforce"] is True
    assert not _legacy_warning(searched.response)


@pytest.mark.parametrize(
    ("message", "listed"),
    [
        pytest.param("hello", True, id="nothing-hidden"),
        pytest.param("{{ states('light.kitchen') }}", False, id="hidden-id"),
        pytest.param("level 99light.kitchen", False, id="id-run-together"),
        pytest.param("{{ states('light.kitchen_strip') }}", True, id="another-id"),
        pytest.param("dim the Kitchen Light at night", False, id="hidden-name"),
        pytest.param(
            "dim the Kitchen Light Strip at night", True, id="name-in-a-visible-name"
        ),
        pytest.param("then run script.unlock", False, id="hidden-script-service"),
    ],
)
@pytest.mark.legacy_component_fallback
async def test_enforce_mode_omits_the_same_automation_with_and_without_the_component(
    hass: HomeAssistant,
    tmp_path: Path,
    client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    listed: bool,
) -> None:
    """The component judges a stored config by its own copy of the rules;
    the search without it judges by the server's. ``light.kitchen`` and a
    script whose entity_id was renamed from ``script.unlock`` are hidden."""
    hass.states.async_set(
        "light.kitchen_strip", "on", {"friendly_name": "Kitchen Light Strip"}
    )
    assert await async_setup_component(
        hass, "script", {"script": {"unlock": {"sequence": []}}}
    )
    er.async_get(hass).async_update_entity(
        "script.unlock", new_entity_id="script.front"
    )
    notify = {"action": "notify.x", "data": {"message": message}}
    await load_automations(
        hass, [automation("kitchen-probe", "Kitchen probe", actions=[notify])]
    )
    save_visibility_config(
        tmp_path,
        VisibilityConfig(
            enabled=True,
            enforce=True,
            exclude_categories=[],
            deny_entity_ids=["light.kitchen", "script.front"],
        ),
    )

    with_component = await _search(client)
    # The component served it: its search command was sent once.
    assert len(with_component.frames) == 1
    # Core no longer answers the command: with the setting on (this test's
    # marker), the search reads Core instead.
    monkeypatch.delitem(hass.data["websocket_api"], SEARCH)
    without_component = await _search(client)

    assert without_component.legacy_reads
    found = {
        route: [hit["friendly_name"] for hit in searched.response["automations"]]
        for route, searched in (
            ("component", with_component),
            ("legacy", without_component),
        )
    }
    expected = ["Kitchen probe"] * listed
    assert found == {"component": expected, "legacy": expected}


@pytest.mark.legacy_component_fallback
async def test_a_hidden_entity_named_after_its_config_entry_is_not_looked_for(
    hass: HomeAssistant,
    tmp_path: Path,
    client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named like its config entry, as the Shopping list's entity is, a hidden
    entity does not close every result that lists the entry (#3377)."""
    MockConfigEntry(domain="test", title="Kitchen Light").add_to_hass(hass)
    notify = {"action": "notify.x", "data": {"message": "dim the Kitchen Light"}}
    await load_automations(
        hass, [automation("kitchen-probe", "Kitchen probe", actions=[notify])]
    )
    _enforce_denying_kitchen_light(tmp_path)

    with_component = await _search(client)
    monkeypatch.delitem(hass.data["websocket_api"], SEARCH)
    without_component = await _search(client)

    assert without_component.legacy_reads
    for searched in (with_component, without_component):
        hits = searched.response["automations"]
        assert [hit["friendly_name"] for hit in hits] == ["Kitchen probe"]


async def test_a_filter_that_does_not_enforce_sends_no_enforce_flag(
    tmp_path: Path, client: HomeAssistantClient
) -> None:
    _deny_kitchen_light(tmp_path)

    searched = await _search(client)

    (frame,) = searched.frames
    assert "enforce" not in frame["visibility"]


async def test_an_allowlist_rides_the_component_with_its_authorization_flag(
    tmp_path: Path, client: HomeAssistantClient
) -> None:
    """The wire flag, not the capability alone, tells the component to apply
    the revised precedence."""
    _allow_kitchen_temp(tmp_path)

    searched = await _search(client)

    assert searched.response["success"] is True
    assert searched.legacy_reads == 0
    (frame,) = searched.frames
    assert frame["visibility"]["allow_entity_ids"] == ["sensor.kitchen_temp"]
    assert frame["visibility"]["allowlist_authorization"] is True


async def test_a_deny_only_filter_still_sends_the_authorization_flag(
    tmp_path: Path, client: HomeAssistantClient
) -> None:
    """The flag rides on the capability, not on an active allowlist, so the
    wire shape does not vary with the config."""
    _deny_kitchen_light(tmp_path)

    searched = await _search(client)

    assert searched.legacy_reads == 0
    (frame,) = searched.frames
    visibility = frame["visibility"]
    assert set(visibility) == _WIRE_KEYS | {"allowlist_authorization"}
    assert visibility["allowlist_authorization"] is True
    assert visibility["deny_entity_ids"] == ["light.kitchen"]


async def test_an_inactive_filter_sends_no_visibility_param(
    tmp_path: Path, client: HomeAssistantClient
) -> None:
    """Nothing for a capable component to exclude, and an older search-only
    component is unaffected."""
    save_visibility_config(tmp_path, VisibilityConfig(enabled=False))

    searched = await _search(client)

    assert searched.response["success"] is True
    assert searched.legacy_reads == 0
    (frame,) = searched.frames
    assert "visibility" not in frame


@pytest.mark.legacy_component_fallback
async def test_a_failing_component_search_falls_back_and_keeps_the_filter(
    hass: HomeAssistant,
    tmp_path: Path,
    client: HomeAssistantClient,
) -> None:
    """A connection dropped during search leaves the REST fallback filtered."""
    _deny_kitchen_light(tmp_path)
    assert await component_api.get_component_caps(client) is not None
    socket = await pooled_socket(client)

    with dropped_on(hass, SEARCH, socket):
        searched = await _search(client)

    assert searched.response["success"] is True
    assert len(searched.frames) == 1
    assert searched.legacy_reads == 1
    assert _legacy_warning(searched.response)
    assert _entity_ids(searched.response) == {"sensor.kitchen_temp"}


@pytest.mark.legacy_component_fallback
async def test_a_component_without_the_search_falls_back_silently_and_invalidates(
    hass: HomeAssistant,
    tmp_path: Path,
    client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _deny_kitchen_light(tmp_path)
    assert await component_api.get_component_caps(client) is not None
    monkeypatch.delitem(hass.data["websocket_api"], SEARCH)

    with invalidations(search_component) as invalidate:
        searched = await _search(client)

    assert searched.response["success"] is True
    assert searched.legacy_reads == 1
    assert _entity_ids(searched.response) == {"sensor.kitchen_temp"}
    assert not _legacy_warning(searched.response)
    invalidate.assert_called_once_with(client)


@pytest.mark.legacy_component_fallback
async def test_an_unreachable_component_socket_falls_back_with_a_warning(
    tmp_path: Path, client: HomeAssistantClient
) -> None:
    """The legacy path reads REST states and the registry bridge, so it does
    not fail the same way; the capability stays cached."""
    _deny_kitchen_light(tmp_path)
    assert await component_api.get_component_caps(client) is not None

    with (
        patch.object(
            search_component,
            "get_websocket_client",
            AsyncMock(side_effect=HomeAssistantConnectionError("socket down")),
        ),
        invalidations(search_component) as invalidate,
    ):
        searched = await _search(client)

    assert searched.response["success"] is True
    assert searched.legacy_reads == 1
    assert _legacy_warning(searched.response)
    assert _entity_ids(searched.response) == {"sensor.kitchen_temp"}
    invalidate.assert_not_called()


async def test_an_unloadable_config_is_searched_by_the_component_and_says_so(
    tmp_path: Path, client: HomeAssistantClient
) -> None:
    """With the component installed the search never takes the route built for
    installations without it: an unreadable config gets the component's
    answer with the filter off and the warning the legacy route gives, which
    fails open the same way."""
    (tmp_path / VISIBILITY_FILENAME).write_text("{ not valid json", encoding="utf-8")

    searched = await _search(client)

    assert searched.response["success"] is True
    assert searched.legacy_reads == 0
    (frame,) = searched.frames
    assert "visibility" not in frame
    assert any(
        "could not be loaded" in w for w in searched.response.get("warnings", [])
    )
    assert _entity_ids(searched.response) == {"light.kitchen", "sensor.kitchen_temp"}
