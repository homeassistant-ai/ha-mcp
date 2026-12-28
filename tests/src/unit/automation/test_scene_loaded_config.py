"""``ha_config_get_scene`` for a scene Core's scene config API does not store.

Core loads such a scene from YAML or from ``scene.create`` and its own
``scene__get_config`` tool returns it; the tool answered CONFIG_NOT_FOUND.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.scene import Scene
from homeassistant.components.scene.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import setup_test_component_platform

from custom_components.ha_mcp_tools import websocket_api
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_scenes import ConfigSceneTools

from .._config_dir_yaml import setup_scenes, write_config_files
from .._core_setup import add_test_entry
from .._tool_errors import error_of

_ON = {"sun.sun": "above_horizon"}


class _IntegrationScene(Scene):
    _attr_name = "Glow party"
    _attr_unique_id = "glow"

    async def async_activate(self, **kwargs: Any) -> None:
        """Not activated here."""


@pytest.fixture
async def tools(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> ConfigSceneTools:
    """The stored scene ``zz`` holds ``scene.yid``, the YAML scene ``yid``'s id."""
    assert await async_setup_component(hass, "llm", {})
    await setup_scenes(
        hass,
        [{"id": "zz", "name": "Yid", "entities": {}}],
        yaml_only=[{"id": "yid", "name": "X Scene", "entities": _ON}],
    )
    return ConfigSceneTools(component_core_client)


@pytest.mark.parametrize("scene_id", ["yid", "scene.x_scene", "scene.made"])
async def test_a_yaml_or_created_scene_is_readable(
    hass: HomeAssistant, tools: ConfigSceneTools, scene_id: str
) -> None:
    await hass.services.async_call(
        "scene", "create", {"scene_id": "made", "entities": _ON}, blocking=True
    )

    result = await tools.ha_config_get_scene(scene_id=scene_id)

    assert result["config"]["entities"]["sun.sun"]["state"] == "above_horizon"
    assert result["source"]["editable"] is False
    assert "config_hash" not in result


@pytest.mark.parametrize("folder", ["", "rooms/"])
async def test_a_secret_in_a_yaml_scene_is_not_returned(
    hass: HomeAssistant, tools: ConfigSceneTools, folder: str
) -> None:
    """Core's own tool answers with the value ``!secret`` resolved to, from the
    ``secrets.yaml`` nearest the file."""
    await write_config_files(
        hass,
        {
            f"{folder}secrets.yaml": "lamp_token: hunter2-lamp\n",
            f"{folder}token.yaml": (
                "- name: Token\n  entities:\n    sun.sun:\n"
                "      state: above_horizon\n      token: !secret lamp_token\n"
            ),
            "configuration.yaml": f"scene: !include {folder}token.yaml\n",
        },
    )
    await hass.services.async_call("scene", "reload", blocking=True)

    result = await tools.ha_config_get_scene(scene_id="scene.token")

    assert result["config"]["entities"]["sun.sun"]["state"] == "above_horizon"
    assert "hunter2" not in str(result)


@pytest.mark.parametrize("redacting", [True, False])
async def test_a_secret_the_component_never_read_is_withheld_or_named(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    request: pytest.FixtureRequest,
    redacting: bool,
) -> None:
    """The component is set up after Core loaded the scene, when its
    ``secrets.yaml`` can no longer be read: nothing tells the secret apart, so
    the config is left out under redact_secrets and flagged without it."""
    if redacting:
        request.getfixturevalue("redact_on")
    assert await async_setup_component(hass, "llm", {})
    await setup_scenes(hass, [], yaml_only=[{"id": "x", "name": "X", "entities": _ON}])
    await write_config_files(
        hass,
        {
            "secrets.yaml": "lamp_token: hunter2-lamp\n",
            "token.yaml": (
                "- name: Token\n  entities:\n    sun.sun:\n"
                "      state: above_horizon\n      token: !secret lamp_token\n"
            ),
            "configuration.yaml": "scene: !include token.yaml\n",
        },
    )
    await hass.services.async_call("scene", "reload", blocking=True)
    await hass.async_block_till_done()
    await write_config_files(hass, {"secrets.yaml": "lamp_token: [unclosed\n"})
    websocket_api.async_register_commands(hass)

    result = await ConfigSceneTools(core_client).ha_config_get_scene(
        scene_id="scene.token"
    )

    [warning] = result["warnings"]
    if redacting:
        assert "hunter2" not in str(result)
        assert result["config"] == {}
        assert "withheld" in warning
    else:
        assert "may not be redacted" in warning


async def test_a_secret_used_as_an_attribute_name_is_not_returned(
    hass: HomeAssistant, tools: ConfigSceneTools
) -> None:
    await write_config_files(
        hass,
        {
            "secrets.yaml": "lamp_token: hunter2-lamp\n",
            "token.yaml": (
                "- name: Token\n  entities:\n    sun.sun:\n"
                "      state: above_horizon\n      ? !secret lamp_token\n      : 5\n"
            ),
            "configuration.yaml": "scene: !include token.yaml\n",
        },
    )
    await hass.services.async_call("scene", "reload", blocking=True)

    result = await tools.ha_config_get_scene(scene_id="scene.token")

    assert result["config"]["entities"]["sun.sun"]["state"] == "above_horizon"
    assert "hunter2" not in str(result)


async def test_a_scene_is_readable_and_redacted_after_secrets_yaml_breaks(
    hass: HomeAssistant, tools: ConfigSceneTools
) -> None:
    """Every YAML scene was refused then, one without a secret included."""
    await write_config_files(
        hass,
        {
            "rooms/secrets.yaml": "lamp_token: hunter2-lamp\nlamp_pin: 471147\n",
            "rooms/token.yaml": (
                "- name: Token\n  entities:\n    sun.sun:\n"
                "      state: above_horizon\n      token: !secret lamp_token\n"
                "      pin: !secret lamp_pin\n      level: 5\n"
            ),
            "configuration.yaml": "scene: !include rooms/token.yaml\n",
        },
    )
    await hass.services.async_call("scene", "reload", blocking=True)
    await hass.async_block_till_done()
    await write_config_files(hass, {"rooms/secrets.yaml": "lamp_token: [unclosed\n"})

    result = await tools.ha_config_get_scene(scene_id="scene.token")

    assert result["config"]["entities"]["sun.sun"]["level"] == 5
    assert "hunter2" not in str(result)
    assert "471147" not in str(result)


async def test_a_secret_state_is_not_returned_from_a_folder_of_its_own(
    hass: HomeAssistant, tools: ConfigSceneTools
) -> None:
    """Such a scene sets no attribute, which named the file it came from."""
    await write_config_files(
        hass,
        {
            "rooms/secrets.yaml": "sky: hunter2-sky\n",
            "rooms/sky.yaml": "- name: Sky\n  entities:\n    sun.sun: !secret sky\n",
            "configuration.yaml": "scene: !include rooms/sky.yaml\n",
        },
    )
    await hass.services.async_call("scene", "reload", blocking=True)

    result = await tools.ha_config_get_scene(scene_id="scene.sky")

    assert "hunter2" not in str(result)


async def test_a_secrets_file_core_can_read_is_read(
    hass: HomeAssistant, tools: ConfigSceneTools
) -> None:
    """An ``!env_var`` in it made every YAML scene unreadable."""
    await write_config_files(
        hass,
        {
            "secrets.yaml": "sky: hunter2-sky\nshell_path: !env_var PATH\n",
            "configuration.yaml": (
                "scene:\n  - name: Sky\n    entities:\n      sun.sun: !secret sky\n"
            ),
        },
    )
    await hass.services.async_call("scene", "reload", blocking=True)

    result = await tools.ha_config_get_scene(scene_id="scene.sky")

    assert "hunter2" not in str(result)


async def test_core_says_why_an_integration_scene_has_no_config(
    hass: HomeAssistant, tools: ConfigSceneTools
) -> None:
    setup_test_component_platform(
        hass, "scene", [_IntegrationScene()], from_config_entry=True
    )
    assert await hass.data[DATA_COMPONENT].async_setup_entry(add_test_entry(hass))
    await hass.async_block_till_done()

    with pytest.raises(ToolError) as exc:
        await tools.ha_config_get_scene(scene_id="scene.glow_party")

    error = error_of(exc)
    assert error["code"] == "CONFIG_NOT_FOUND"
    assert "comes from an integration" in error["message"]
