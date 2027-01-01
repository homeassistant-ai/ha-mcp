"""Scene activation through ``ha_config_set_scene(activate=True)`` on real Core.

The scenes live in Core's ``scenes.yaml`` and switch ``input_boolean.tv``, so
an activation shows as Core's state, and a write's activation can only apply
the new snapshot once Core's ``scene.reload`` (scheduled after the config
API's answer) has run.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from homeassistant import config as conf_util
from homeassistant.components.scene import Scene
from homeassistant.components.scene.const import DATA_COMPONENT
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import setup_test_component_platform

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.backup_manager import get_backup_manager
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.client.websocket_client import HomeAssistantWebSocketClient
from ha_mcp.config import get_global_settings, reset_global_settings
from ha_mcp.tools import config_write_helpers, scene_save, ws_waiters
from ha_mcp.tools.tools_config_scenes import ConfigSceneTools

from .._command_faults import registry_lookup_failing, unanswered
from .._config_dir_yaml import remove_yaml_only_scenes, setup_scenes, write_config_files
from .._core_setup import add_test_entry
from .._receipt_faults import at_entity_wait
from .._switched_states import set_up_call_action
from .._tool_errors import error_body, error_of
from ._refused_reload import allow_refused_reload

_WRITE_MODES = ("config", "python_transform")


async def _scene(hass: HomeAssistant, entities: dict[str, Any]) -> None:
    """``movie_night`` (named "Film Night", so ``scene.film_night``) in scenes.yaml."""
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"tv": {}}}
    )
    await setup_scenes(
        hass, [{"id": "movie_night", "name": "Film Night", "entities": entities}]
    )


async def _disabled_scene(hass: HomeAssistant, entities: dict[str, Any]) -> None:
    """``_scene``, with ``scene.film_night`` disabled by the user."""
    await _scene(hass, entities)
    _disable(hass)
    await hass.async_block_till_done()


def _disable(hass: HomeAssistant) -> None:
    er.async_get(hass).async_update_entity(
        "scene.film_night", disabled_by=er.RegistryEntryDisabler.USER
    )


class _FarScene(Scene):
    """An integration's scene whose device cannot be reached."""

    _attr_name = "Far"
    reachable = True
    ran = False
    error: str | None = None

    @property
    def available(self) -> bool:
        return self.reachable

    async def async_activate(self, **kwargs: Any) -> None:
        if self.error:
            raise HomeAssistantError(self.error)
        self.ran = True


async def _far_scene(hass: HomeAssistant, *, available: bool = True) -> _FarScene:
    """``scene.far``, with Core's action tool set up."""
    await set_up_call_action(hass)
    scene = _FarScene()
    scene.reachable = available
    setup_test_component_platform(hass, "scene", [scene], from_config_entry=True)
    assert await async_setup_component(hass, "scene", {})
    assert await hass.data[DATA_COMPONENT].async_setup_entry(add_test_entry(hass))
    await hass.async_block_till_done()
    return scene


def _tv(hass: HomeAssistant) -> str:
    state = hass.states.get("input_boolean.tv")
    assert state is not None
    return state.state


async def _write_and_activate(
    tools: ConfigSceneTools, mode: str, entities: dict[str, Any]
) -> dict[str, Any]:
    """Write ``movie_night``'s ``entities`` through ``mode`` with ``activate=True``."""
    if mode == "config":
        return await tools.ha_config_set_scene(
            scene_id="movie_night",
            config={"name": "Film Night", "entities": entities},
            force_replace=True,
            activate=True,
            wait=False,
            MandatoryBPS=False,
        )
    current = await tools.ha_config_get_scene(scene_id="movie_night")
    return await tools.ha_config_set_scene(
        scene_id="movie_night",
        python_transform=f"config['entities'] = {entities!r}",
        config_hash=current["config_hash"],
        activate=True,
        wait=False,
        MandatoryBPS=False,
    )


@pytest.mark.parametrize("scene_id", ["scene.film_night", "movie_night"])
async def test_activate_alone_applies_the_scene_without_writing_it(
    hass: HomeAssistant, core_client: HomeAssistantClient, scene_id: str
) -> None:
    """An entity_id or a storage key activates the scene; its config is untouched."""
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})
    assert _tv(hass) == "off"

    with patch.object(
        core_client, "upsert_scene_config", wraps=core_client.upsert_scene_config
    ) as upsert:
        result = await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id=scene_id, activate=True, MandatoryBPS=False
        )

    assert result["action"] == "activate"
    assert result["entity_id"] == "scene.film_night"
    assert result["activated"] is True
    assert _tv(hass) == "on"
    upsert.assert_not_awaited()


async def test_activate_unknown_scene_is_entity_not_found(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's ``scene.turn_on`` accepts an unknown entity silently, so the tool
    must refuse it before calling the service."""
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})

    with (
        patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as call_service,
        pytest.raises(ToolError) as exc,
    ):
        await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id="scene.missing", activate=True
        )

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"
    call_service.assert_not_awaited()


async def test_a_failed_state_read_is_no_missing_scene(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core answers 500 for ``scene.broken``'s state (an attribute it cannot
    serialize): the activation fails with that error, not as a missing or
    disabled scene, and calls no service."""
    hass.states.async_set("scene.broken", "on", {"unserializable": object()})

    with (
        patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as call_service,
        pytest.raises(ToolError) as exc,
    ):
        await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id="scene.broken", activate=True
        )

    assert "500" in error_of(exc)["message"]
    assert "enabled=True" not in str(error_of(exc))
    call_service.assert_not_awaited()


async def test_activate_by_key_never_reaches_the_scene_named_after_it(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``key_a`` ("First") has no registered entity yet, while ``key_b``
    ("Key A") is ``scene.key_a``: activating ``key_a`` turns on neither."""
    monkeypatch.setattr("ha_mcp.tools.entity_registration.RESOLVE_TIMEOUT", 0.05)
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"tv": {}}}
    )
    on = {"input_boolean.tv": {"state": "on"}}
    await setup_scenes(
        hass,
        [
            {"id": "key_a", "name": "First", "entities": on},
            {"id": "key_b", "name": "Key A", "entities": on},
        ],
    )
    er.async_get(hass).async_update_entity("scene.first", new_unique_id="pending")

    with pytest.raises(ToolError) as exc:
        await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id="key_a", activate=True
        )

    body = error_body(exc)
    assert (body["error"]["code"], body.get("scene_id")) == (
        "ENTITY_NOT_FOUND",
        "key_a",
    )
    assert _tv(hass) == "off"


async def test_activate_by_the_id_of_a_yaml_scene_outside_scenes_yaml(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's config API reads only ``scenes.yaml``, yet ``key_b`` ("Other")
    from ``configuration.yaml`` is still a scene id: activating it turns on
    ``scene.other``, not ``scene.key_b``, which is the stored scene "Key B"."""
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"tv": {}, "lamp": {}}}
    )
    await setup_scenes(
        hass,
        [{"id": "zz", "name": "Key B", "entities": {"input_boolean.lamp": "on"}}],
        yaml_only=[
            {"id": "key_b", "name": "Other", "entities": {"input_boolean.tv": "on"}}
        ],
    )

    result = await ConfigSceneTools(core_client).ha_config_set_scene(
        scene_id="key_b", activate=True
    )

    assert result["entity_id"] == "scene.other"
    await hass.async_block_till_done()
    lamp = hass.states.get("input_boolean.lamp")
    assert (_tv(hass), lamp and lamp.state) == ("on", "off")


@pytest.mark.parametrize("scene_id", ["gone", "scene.gone"])
async def test_activate_a_removed_yaml_scene_is_entity_unavailable(
    hass: HomeAssistant, core_client: HomeAssistantClient, scene_id: str
) -> None:
    """``gone`` was a YAML scene; after its removal Core keeps ``scene.gone``
    as an unavailable restored state, and its ``scene.turn_on`` would skip it
    without an error, so the tool refuses before calling the service."""
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"tv": {}}}
    )
    await setup_scenes(
        hass,
        [],
        yaml_only=[
            {"id": "gone", "name": "Gone", "entities": {"input_boolean.tv": "on"}}
        ],
    )
    await remove_yaml_only_scenes(hass)
    state = hass.states.get("scene.gone")
    assert state is not None and state.attributes.get("restored") is True

    with (
        patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as call_service,
        pytest.raises(ToolError) as exc,
    ):
        await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id=scene_id, activate=True
        )

    assert error_of(exc)["code"] == "ENTITY_UNAVAILABLE"
    assert "ha_remove_entity(entity_id='scene.gone')" in error_of(exc)["suggestions"][0]
    call_service.assert_not_awaited()
    assert _tv(hass) == "off"


async def test_activate_an_unavailable_scene_is_entity_unavailable(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """``scene.film_night`` reports unavailable without a restored state: Core
    would skip it, so nothing is called and the step is to retry."""
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})
    hass.states.async_set("scene.film_night", "unavailable")

    with (
        patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as call_service,
        pytest.raises(ToolError) as exc,
    ):
        await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id="scene.film_night", activate=True
        )

    assert error_of(exc)["code"] == "ENTITY_UNAVAILABLE"
    assert "Retry once the integration" in error_of(exc)["suggestions"][0]
    call_service.assert_not_awaited()
    assert _tv(hass) == "off"


async def test_core_activates_a_scene_through_the_component(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_call_action(hass)
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})

    result = await ConfigSceneTools(component_core_client).ha_config_set_scene(
        scene_id="movie_night", activate=True, MandatoryBPS=False
    )

    assert (result["entity_id"], result["activated"]) == ("scene.film_night", True)
    assert _tv(hass) == "on"


async def _refusal(client: HomeAssistantClient, scene_id: str) -> dict[str, Any]:
    with pytest.raises(ToolError) as exc:
        await ConfigSceneTools(client).ha_config_set_scene(
            scene_id=scene_id, activate=True
        )
    return error_of(exc)


async def test_a_disabled_scene_is_not_reported_as_activated(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core's action tool answers success although it has no such entity."""
    await set_up_call_action(hass)
    await _disabled_scene(hass, {"input_boolean.tv": {"state": "on"}})

    error = await _refusal(component_core_client, "scene.film_night")

    assert error["code"] == "ENTITY_NOT_FOUND"
    assert "enabled=True" in error["suggestions"][0]
    assert _tv(hass) == "off"


async def test_a_scene_whose_state_cannot_be_read_was_not_activated(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The connection is lost before the activation is sent, so nothing ran,
    alone or after a write."""
    await set_up_call_action(hass)
    await _scene(hass, {"input_boolean.tv": {"state": "off"}})

    with patch.object(
        component_core_client,
        "get_entity_state",
        AsyncMock(side_effect=HomeAssistantConnectionError("connection lost")),
    ):
        written = await _write_and_activate(
            ConfigSceneTools(component_core_client),
            "config",
            {"input_boolean.tv": {"state": "on"}},
        )
        error = await _refusal(component_core_client, "scene.film_night")

    assert (written["success"], written["activated"]) == (True, False)
    assert "was not activated" in error["message"]
    assert "may have been applied" not in str([written, error])


async def test_an_unreachable_scene_is_not_reported_as_activated(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core's action tool answers success although it skipped the scene."""
    scene = await _far_scene(hass, available=False)

    error = await _refusal(component_core_client, "scene.far")

    assert error["code"] == "ENTITY_UNAVAILABLE"
    assert "unavailable" in error["message"]
    assert "Retry once the integration" in error["suggestions"][0]
    assert not scene.ran


async def test_a_scene_that_reports_no_activation_is_named_unconfirmed(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The scene is out of reach but its state does not say so yet: Core skips
    it and answers success."""
    scene = await _far_scene(hass)
    scene.reachable = False

    result = await ConfigSceneTools(component_core_client).ha_config_set_scene(
        scene_id="scene.far", activate=True
    )

    assert not scene.ran
    assert result["activated"] is None
    assert any("reported no activation" in w for w in result["warnings"])


async def test_an_activation_the_integration_fails_is_its_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    scene = await _far_scene(hass)
    scene.error = "the bridge is offline"

    error = await _refusal(component_core_client, "scene.far")

    assert error["code"] == "SERVICE_CALL_FAILED"
    assert "the bridge is offline" in error["message"]


async def test_an_activation_without_an_answer_may_have_run(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core stopped answering after the call was sent, alone or after a write."""
    await set_up_call_action(hass)
    await _scene(hass, {"input_boolean.tv": {"state": "off"}})

    async with unanswered(hass, "ha_mcp_tools/call_action", monkeypatch):
        written = await _write_and_activate(
            ConfigSceneTools(component_core_client),
            "config",
            {"input_boolean.tv": {"state": "on"}},
        )
        error = await _refusal(component_core_client, "scene.film_night")

    assert written["success"] is True
    assert any("may have been applied" in w for w in written["warnings"])
    assert "may have been applied" in error["message"]


async def test_a_write_of_a_disabled_scene_stands_beside_its_refused_activation(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_call_action(hass)
    await _disabled_scene(hass, {"input_boolean.tv": {"state": "off"}})

    result = await _write_and_activate(
        ConfigSceneTools(component_core_client),
        "config",
        {"input_boolean.tv": {"state": "on"}},
    )

    assert (result["success"], result["activated"]) == (True, False)
    assert result["activation_error"]["message"]


async def test_with_the_component_a_non_admin_token_activates_nothing(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The component answers administrators only, as for ``ha_call_service``."""
    await set_up_call_action(hass)
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})
    for user in await hass.auth.async_get_users():
        if not user.system_generated:
            await hass.auth.async_update_user(user, group_ids=["system-users"])

    error = await _refusal(component_core_client, "scene.film_night")

    assert error["code"] == "AUTH_INSUFFICIENT_PERMISSIONS"
    assert _tv(hass) == "off"


async def test_a_scene_core_only_restored_is_unavailable_not_missing(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_call_action(hass)
    gone = {"id": "gone", "name": "Gone", "entities": {"input_boolean.tv": "on"}}
    await setup_scenes(hass, [], yaml_only=[gone])
    await remove_yaml_only_scenes(hass)

    error = await _refusal(component_core_client, "scene.gone")

    assert error["code"] == "ENTITY_UNAVAILABLE"
    assert "ha_remove_entity(entity_id='scene.gone')" in error["suggestions"][0]


@pytest.mark.parametrize(
    "scene_id", ["scene.{{ 'film' }}_night", "scene.film_night,scene.nope"]
)
async def test_only_one_literal_scene_is_activated(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, scene_id: str
) -> None:
    """Core's action would render the template or split the list, and so activate
    a scene that a tool policy on ``scene_id`` did not judge; Core's state read
    knows neither."""
    await set_up_call_action(hass)
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})

    error = await _refusal(component_core_client, scene_id)

    assert error["code"] == "ENTITY_NOT_FOUND"
    assert _tv(hass) == "off"


async def test_activate_by_key_whose_config_read_fails_activates_nothing(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``key_a`` has no registered entity and ``key_b`` holds ``scene.key_a``:
    when the config read of ``key_a`` fails with anything but Core's admin
    refusal, the error surfaces and ``scene.key_a`` stays off."""
    monkeypatch.setattr("ha_mcp.tools.entity_registration.RESOLVE_TIMEOUT", 0.05)
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"tv": {}}}
    )
    on = {"input_boolean.tv": {"state": "on"}}
    await setup_scenes(
        hass,
        [
            {"id": "key_a", "name": "First", "entities": on},
            {"id": "key_b", "name": "Key A", "entities": on},
        ],
    )
    er.async_get(hass).async_update_entity("scene.first", new_unique_id="pending")
    # Core keeps the loaded scenes but can no longer read their config.
    await write_config_files(hass, {"scenes.yaml": "- id: [unclosed\n"})
    statuses: list[int] = []

    async def record(response: httpx.Response) -> None:
        if response.url.path.endswith("/config/scene/config/key_a"):
            statuses.append(response.status_code)

    core_client.httpx_client.event_hooks["response"].append(record)
    with pytest.raises(ToolError):
        await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id="key_a", activate=True
        )

    assert statuses and all(status >= 500 for status in statuses)
    assert _tv(hass) == "off"


@pytest.mark.parametrize(
    ("scene_id", "entity_id"),
    [("movie_night", "scene.film_night"), ("no_id", "scene.no_id")],
)
async def test_a_non_admin_token_activates_by_bare_id(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    scene_id: str,
    entity_id: str,
) -> None:
    """Core lets only admins read ``scenes.yaml``: a stored scene activates
    through its registry entry, an id-less YAML scene by its slug."""
    assert await async_setup_component(hass, "auth", {})
    for user in await hass.auth.async_get_users():
        if not user.system_generated:
            await hass.auth.async_update_user(user, group_ids=["system-users"])
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"tv": {}}}
    )
    on = {"input_boolean.tv": "on"}
    await setup_scenes(
        hass,
        [{"id": "movie_night", "name": "Film Night", "entities": on}],
        yaml_only=[{"name": "No Id", "entities": on}],
    )

    result = await ConfigSceneTools(core_client).ha_config_set_scene(
        scene_id=scene_id, activate=True
    )

    assert await core_client.token_is_admin() is False
    assert result["entity_id"] == entity_id
    await hass.async_block_till_done()
    assert _tv(hass) == "on"


async def test_activate_alone_refuses_a_category(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """A category needs a config write; activating alone cannot assign one."""
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})

    with (
        patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as call_service,
        pytest.raises(ToolError) as exc,
    ):
        await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id="scene.film_night", activate=True, category="evening"
        )

    assert "category" in str(exc.value).lower()
    call_service.assert_not_awaited()
    assert _tv(hass) == "off"


async def test_activate_alone_without_an_answer_may_have_run(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})

    with (
        patch.object(
            core_client,
            "call_service",
            AsyncMock(side_effect=HomeAssistantConnectionError("connection lost")),
        ),
        pytest.raises(ToolError) as exc,
    ):
        await ConfigSceneTools(core_client).ha_config_set_scene(
            scene_id="scene.film_night", activate=True
        )

    assert "may have been applied" in error_of(exc)["message"]


@pytest.mark.parametrize("mode", _WRITE_MODES)
async def test_write_activates_the_new_snapshot_after_cores_reload(
    hass: HomeAssistant, core_client: HomeAssistantClient, mode: str
) -> None:
    """Core answers the write before its scene reload runs; activating then
    would apply the previous snapshot (here: leave the TV off)."""
    await _scene(hass, {"input_boolean.tv": {"state": "off"}})
    tools = ConfigSceneTools(core_client)
    calls_at_reload: list[tuple[int, int]] = []
    read_configuration = conf_util.async_hass_config_yaml

    async def slow_read(hass: HomeAssistant) -> dict[str, Any]:
        # In-process the reload finishes before the tool's next requests; on a
        # real install reading the configuration takes longer than they do.
        await asyncio.sleep(0.3)
        return await read_configuration(hass)

    with (
        patch.object(conf_util, "async_hass_config_yaml", slow_read),
        patch.object(
            core_client, "upsert_scene_config", wraps=core_client.upsert_scene_config
        ) as upsert,
        patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as call_service,
    ):

        @callback
        def reloaded(_event: Event) -> None:
            calls_at_reload.append((upsert.await_count, call_service.await_count))

        unsubscribe = hass.bus.async_listen("scene_reloaded", reloaded)
        try:
            result = await _write_and_activate(
                tools, mode, {"input_boolean.tv": {"state": "on"}}
            )
        finally:
            unsubscribe()

    # Written, then reloaded, and only then activated.
    assert calls_at_reload == [(1, 0)]
    call_service.assert_awaited_once()
    assert result["activated"] is True
    assert not any("reload" in w for w in result.get("warnings", []))
    assert _tv(hass) == "on"


@pytest.mark.parametrize("mode", _WRITE_MODES)
async def test_write_whose_activation_fails_still_reports_the_write(
    hass: HomeAssistant, core_client: HomeAssistantClient, mode: str
) -> None:
    """The scene names a light whose integration is not set up, so Core refuses
    ``scene.turn_on``; the config is written all the same."""
    await _scene(hass, {"input_boolean.tv": {"state": "off"}})
    hass.states.async_set("light.tv", "off")

    result = await _write_and_activate(
        ConfigSceneTools(core_client), mode, {"light.tv": {"state": "on"}}
    )

    assert result["success"] is True
    assert result["activated"] is False
    assert result["activation_error"]["message"]
    stored = await ConfigSceneTools(core_client).ha_config_get_scene(
        scene_id="movie_night"
    )
    assert stored["config"]["entities"] == {"light.tv": {"state": "on"}}


@pytest.mark.parametrize("mode", _WRITE_MODES)
async def test_write_does_not_activate_a_disabled_scene(
    hass: HomeAssistant, core_client: HomeAssistantClient, mode: str
) -> None:
    """``scene.film_night`` is disabled, so it has no state and Core's
    ``scene.turn_on`` would skip it: the write stands, without an activation,
    and its error names the step to enable the scene."""
    await _disabled_scene(hass, {"input_boolean.tv": {"state": "off"}})

    with patch.object(
        core_client, "call_service", wraps=core_client.call_service
    ) as call_service:
        result = await _write_and_activate(
            ConfigSceneTools(core_client), mode, {"input_boolean.tv": {"state": "on"}}
        )

    call_service.assert_not_awaited()
    assert result["success"] is True
    assert result["activated"] is False
    step = "ha_set_entity(entity_id='scene.film_night', enabled=True)"
    assert step in result["activation_error"]["suggestions"][0]
    assert _tv(hass) == "off"


def _short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scene tool's entity wait gives up after 0.1 s."""
    monkeypatch.setattr(
        ws_waiters,
        "wait_for_entity_registered",
        functools.partial(ws_waiters.wait_for_entity_registered, timeout=0.1),
    )


async def test_a_scene_created_again_under_a_disabled_ones_id_is_named_disabled(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core gives a scene created again under a removed scene's id the removed
    entry's ``disabled_by`` back and never adds a disabled entry's entity: the
    reply says it is disabled, not only that it has no state yet."""
    await _disabled_scene(hass, {"input_boolean.tv": {"state": "off"}})
    tools = ConfigSceneTools(core_client)
    await tools.ha_config_remove_scene(scene_id="movie_night")
    _short_wait(monkeypatch)

    result = await tools.ha_config_set_scene(
        scene_id="movie_night",
        config={"name": "Film Night", "entities": {"input_boolean.tv": "on"}},
        MandatoryBPS=False,
    )

    assert result["success"] is True
    assert result["no_state_yet"] == ["scene.film_night"]
    assert result["disabled_by"]


async def _write_losing_the_state(
    hass: HomeAssistant, core_client: HomeAssistantClient, also: Callable[[], object]
) -> dict[str, Any]:
    """Write the enabled ``movie_night`` while its state is gone from the
    moment the wait starts; ``also`` runs at that moment too.

    Core answers the write before its ``scene.reload`` has run, so the reload
    may still add the state back during the wait: each state it writes is
    removed again before anything else reads it.
    """
    unsubscribe: list[Callable[[], None]] = []

    @callback
    def keep_it_gone(event: Event[EventStateChangedData]) -> None:
        if event.data["new_state"] is not None:
            hass.states.async_remove("scene.film_night")

    def lose_the_state() -> None:
        hass.states.async_remove("scene.film_night")
        unsubscribe.append(
            async_track_state_change_event(hass, "scene.film_night", keep_it_gone)
        )
        also()

    try:
        with at_entity_wait(hass, lose_the_state):
            return await ConfigSceneTools(core_client).ha_config_set_scene(
                scene_id="movie_night",
                config={"name": "Film Night", "entities": {"input_boolean.tv": "on"}},
                force_replace=True,
                MandatoryBPS=False,
            )
    finally:
        for stop in unsubscribe:
            stop()


async def test_an_enabled_scene_late_to_get_a_state_is_not_named_disabled(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An enabled scene whose state is not there within the wait is listed
    as having none yet: nothing points it at a step it does not need."""
    await _scene(hass, {"input_boolean.tv": {"state": "off"}})
    _short_wait(monkeypatch)

    result = await _write_losing_the_state(hass, core_client, lambda: None)

    assert result["success"] is True
    assert result["no_state_yet"], result
    assert "disabled_by" not in result


async def test_a_registry_error_after_the_wait_keeps_the_write_and_its_warning(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core answers the registry read that picks the warning with an error:
    the write that landed still succeeds and names that error."""
    await _scene(hass, {"input_boolean.tv": {"state": "off"}})
    _short_wait(monkeypatch)

    with ExitStack() as stack:
        result = await _write_losing_the_state(
            hass,
            core_client,
            lambda: stack.enter_context(registry_lookup_failing(hass)),
        )

    assert result["success"] is True
    assert any("registry unavailable" in w for w in result["warnings"]), result


@pytest.mark.parametrize("mode", _WRITE_MODES)
async def test_a_write_whose_reload_cannot_be_watched_reloads_before_activating(
    hass: HomeAssistant, core_client: HomeAssistantClient, mode: str
) -> None:
    """Without the reload event the tool cannot know the new states are loaded,
    so it has Core reload the scenes and answer when that is done."""
    await _scene(hass, {"input_boolean.tv": {"state": "off"}})

    with (
        patch.object(
            HomeAssistantWebSocketClient,
            "subscribe_events",
            AsyncMock(side_effect=HomeAssistantConnectionError("connection lost")),
        ),
        patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as call_service,
    ):
        result = await _write_and_activate(
            ConfigSceneTools(core_client), mode, {"input_boolean.tv": {"state": "on"}}
        )

    assert [call.args[1] for call in call_service.await_args_list] == [
        "reload",
        "turn_on",
    ]
    assert result["activated"] is True
    # Core's own answer to that reload is passed on.
    assert result["reload"]["context"]["id"]
    await hass.async_block_till_done()
    assert _tv(hass) == "on"


@pytest.mark.parametrize("mode", _WRITE_MODES)
async def test_a_scene_reload_core_refuses_is_reported_and_activates_nothing(
    hass: HomeAssistant, core_client: HomeAssistantClient, mode: str
) -> None:
    """Another broken file keeps Core from loading the written scene: activating
    would set its previous states, and Core's own error says why."""
    allow_refused_reload(hass)
    await _scene(hass, {"input_boolean.tv": {"state": "off"}})
    broken = HomeAssistantError("missing.yaml could not be read")

    with (
        patch.object(conf_util, "async_hass_config_yaml", side_effect=broken),
        patch.object(
            scene_save,
            "config_reload_waiter",
            functools.partial(config_write_helpers.config_reload_waiter, timeout=0.1),
        ),
    ):
        result = await _write_and_activate(
            ConfigSceneTools(core_client), mode, {"input_boolean.tv": {"state": "on"}}
        )

    assert result["success"] is True
    assert result["activated"] is False
    assert "missing.yaml" in result["activation_error"]["message"]
    assert _tv(hass) == "off"


async def test_only_a_write_takes_a_scene_backup(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Activating alone changes no config, so it leaves no restore point."""
    monkeypatch.setenv("ENABLE_AUTO_BACKUP", "true")
    monkeypatch.setenv("HAMCP_BACKUP_DIR", str(tmp_path / "backups"))
    reset_global_settings()
    await _scene(hass, {"input_boolean.tv": {"state": "on"}})
    tools = ConfigSceneTools(core_client)

    def scene_snapshots() -> list[dict[str, Any]]:
        manager = get_backup_manager(core_client, get_global_settings())
        return manager.list_snapshots(domain="scene")

    await tools.ha_config_set_scene(scene_id="movie_night", activate=True)
    assert scene_snapshots() == []

    await tools.ha_config_set_scene(
        scene_id="movie_night",
        config={"name": "Film Night", "entities": {"input_boolean.tv": "off"}},
        force_replace=True,
        activate=True,
        wait=False,
    )
    assert len(scene_snapshots()) == 1
