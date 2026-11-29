"""A full config may replace an existing script or scene only with its hash.

Without ``config_hash`` or ``force_replace``, a client resending a stale copy
would silently undo changes other clients made since it read.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.errors import ErrorCode
from ha_mcp.tools.tools_config_scenes import ConfigSceneTools
from ha_mcp.tools.tools_config_scripts import ConfigScriptTools

from ._scripts_core import BODY, KEY, NEW_SEQUENCE, TRANSFORM, stored_scripts
from ._scripts_core import tools as tools
from ._tool_errors import error_body, error_of
from ._tools_config_scenes_core import (
    TV_ON,
    config_hash,
    integration_scene,
    scene,
    scene_tools,
    stored_scene,
    upserts,
)

NEW_SCRIPT = {"alias": "Morning", "sequence": NEW_SEQUENCE}
NEW_STATE = {"input_boolean.tv": {"state": "off"}}


@pytest.fixture(name="scenes")
async def _scenes(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> ConfigSceneTools:
    """``test_scene`` is stored."""
    return await scene_tools(
        hass, core_client, monkeypatch, [scene("test_scene", "Test Scene")]
    )


class TestScript:
    @pytest.mark.parametrize("script_id", [KEY, f"script.{KEY}"])
    async def test_a_hashless_replace_of_a_stored_script_is_refused_and_writes_nothing(
        self, hass: HomeAssistant, tools: ConfigScriptTools, script_id: str
    ) -> None:
        """A stale resend would overwrite another client's edit, by key or
        by entity id."""
        with pytest.raises(ToolError) as exc:
            await tools.ha_config_set_script(script_id=script_id, config=NEW_SCRIPT)

        assert error_body(exc)["parameter"] == "config_hash"
        assert error_body(exc)["write_committed"] is False
        assert (await stored_scripts(hass))[KEY] == BODY

    async def test_a_replace_with_the_current_hash_is_written(
        self, hass: HomeAssistant, tools: ConfigScriptTools
    ) -> None:
        current = await tools.ha_config_get_script(script_id=KEY)

        result = await tools.ha_config_set_script(
            script_id=KEY, config=NEW_SCRIPT, config_hash=current["config_hash"]
        )

        assert result["operation"] == "updated"
        assert (await stored_scripts(hass))[KEY]["sequence"] == NEW_SEQUENCE

    async def test_force_replace_overwrites_without_a_hash(
        self, hass: HomeAssistant, tools: ConfigScriptTools
    ) -> None:
        result = await tools.ha_config_set_script(
            script_id=KEY, config=NEW_SCRIPT, force_replace=True
        )

        assert result["operation"] == "updated"
        assert (await stored_scripts(hass))[KEY]["sequence"] == NEW_SEQUENCE

    @pytest.mark.parametrize("passed", ["stale", ""], ids=["stale", "empty"])
    async def test_force_replace_still_checks_a_hash_that_is_passed(
        self, hass: HomeAssistant, tools: ConfigScriptTools, passed: str
    ) -> None:
        """An empty hash is passed too: it used to skip the check."""
        with pytest.raises(ToolError) as exc:
            await tools.ha_config_set_script(
                script_id=KEY,
                config=NEW_SCRIPT,
                config_hash=passed,
                force_replace=True,
            )

        assert "conflict" in error_body(exc)["error"]["message"]
        assert (await stored_scripts(hass))[KEY] == BODY

    async def test_creating_a_script_needs_no_hash(
        self, hass: HomeAssistant, tools: ConfigScriptTools
    ) -> None:
        result = await tools.ha_config_set_script(
            script_id="brand_new", config=NEW_SCRIPT
        )

        assert result["operation"] == "created"
        assert "brand_new" in await stored_scripts(hass)

    @pytest.mark.parametrize(
        "arguments",
        [{"python_transform": TRANSFORM}, {"run": "start"}, {"category": "x"}],
    )
    async def test_force_replace_without_config_is_refused(
        self, tools: ConfigScriptTools, arguments: dict[str, Any]
    ) -> None:
        with pytest.raises(ToolError) as exc:
            await tools.ha_config_set_script(
                script_id=KEY, force_replace=True, **arguments
            )

        assert error_body(exc)["parameter"] == "force_replace"


class TestScene:
    async def test_a_hashless_replace_of_a_stored_scene_is_refused_and_writes_nothing(
        self, hass: HomeAssistant, scenes: ConfigSceneTools
    ) -> None:
        with pytest.raises(ToolError) as exc:
            await scenes.ha_config_set_scene(
                scene_id="test_scene", config={"entities": NEW_STATE}
            )

        assert error_body(exc)["write_committed"] is False
        assert (await stored_scene(hass, "test_scene"))["entities"] == TV_ON

    async def test_a_capture_replace_of_a_stored_scene_is_refused(
        self, hass: HomeAssistant, scenes: ConfigSceneTools
    ) -> None:
        with pytest.raises(ToolError) as exc:
            await scenes.ha_config_set_scene(
                scene_id="test_scene",
                config={"name": "Test Scene"},
                capture_entities=["input_boolean.tv"],
            )

        assert error_body(exc)["parameter"] == "config_hash"
        assert error_body(exc)["write_committed"] is False
        assert (await stored_scene(hass, "test_scene"))["entities"] == TV_ON

    async def test_a_missing_hash_is_reported_with_the_other_input_problems(
        self, hass: HomeAssistant, scenes: ConfigSceneTools
    ) -> None:
        """One response lists every input problem, so a retry fixes all."""
        with pytest.raises(ToolError) as exc:
            await scenes.ha_config_set_scene(
                scene_id="test_scene",
                config={"name": "Test Scene", "entities": NEW_STATE},
                category="no_such_category",
            )

        message = error_body(exc)["error"]["message"]
        assert "config_hash" in message and "no_such_category" in message
        assert (await stored_scene(hass, "test_scene"))["entities"] == TV_ON

    async def test_a_replace_with_the_current_hash_is_written(
        self, hass: HomeAssistant, scenes: ConfigSceneTools
    ) -> None:
        result = await scenes.ha_config_set_scene(
            scene_id="test_scene",
            config={"entities": NEW_STATE},
            config_hash=await config_hash(scenes, "test_scene"),
            wait=False,
        )

        assert result["success"] is True
        assert (await stored_scene(hass, "test_scene"))["entities"] == NEW_STATE

    async def test_force_replace_overwrites_without_a_hash(
        self, hass: HomeAssistant, scenes: ConfigSceneTools
    ) -> None:
        result = await scenes.ha_config_set_scene(
            scene_id="test_scene",
            config={"entities": NEW_STATE},
            force_replace=True,
            wait=False,
        )

        assert result["success"] is True
        assert (await stored_scene(hass, "test_scene"))["entities"] == NEW_STATE

    async def test_creating_a_scene_needs_no_hash(
        self,
        hass: HomeAssistant,
        scenes: ConfigSceneTools,
        core_client: HomeAssistantClient,
    ) -> None:
        with upserts(core_client) as upserted:
            result = await scenes.ha_config_set_scene(
                scene_id="brand_new",
                config={"name": "Brand New", "entities": TV_ON},
                wait=False,
            )

        assert result["success"] is True
        upserted.assert_awaited_once()

    async def test_a_scene_without_stored_config_keeps_its_not_found_error(
        self, hass: HomeAssistant, scenes: ConfigSceneTools
    ) -> None:
        """The integration's scene has nothing to hash, so the hash demand
        must not mask that it cannot be edited here."""
        entity_id = integration_scene(hass)

        with pytest.raises(ToolError) as exc:
            await scenes.ha_config_set_scene(
                scene_id=entity_id, config={"entities": NEW_STATE}
            )

        assert error_of(exc)["code"] == ErrorCode.CONFIG_NOT_FOUND.value

    @pytest.mark.parametrize(
        "arguments", [{"activate": True}, {"category": "x", "activate": True}]
    )
    async def test_force_replace_without_config_is_refused(
        self, scenes: ConfigSceneTools, arguments: dict[str, Any]
    ) -> None:
        with pytest.raises(ToolError) as exc:
            await scenes.ha_config_set_scene(
                scene_id="test_scene", force_replace=True, **arguments
            )

        assert error_body(exc)["parameter"] == "force_replace"
