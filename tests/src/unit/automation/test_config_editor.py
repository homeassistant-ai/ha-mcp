"""Automations, scripts and scenes written at the version the caller read,
through Core's own config editor.

Core 2026.12 has no config editor, so the tests that need it are skipped there:
drop ``since_2027_1`` once 2027.1 is released.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components import automation, scene, script
from homeassistant.core import HomeAssistant
from homeassistant.util.yaml import load_yaml

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import entity_registration
from ha_mcp.tools.tools_config_automations import AutomationConfigTools
from ha_mcp.tools.tools_config_scenes import ConfigSceneTools
from ha_mcp.tools.tools_config_scripts import ConfigScriptTools

from .._config_dir_yaml import setup_from_configuration, write_config_files
from .._receipt_faults import on_receipt
from .._tool_errors import error_body
from ._refused_reload import allow_refused_reload

since_2027_1 = pytest.mark.skipif(
    not hasattr(automation, "async_get_config_editor"),
    reason="Core 2026.12 has no config editor",
)

_KEY = "morning"
_EDITOR = "ha_mcp_tools/config_editor"
_MODULES: dict[str, Any] = {"automation": automation, "script": script, "scene": scene}
_BODIES: dict[str, dict[str, Any]] = {
    "automation": {"alias": "Morning", "triggers": [], "actions": []},
    "script": {"alias": "Morning", "sequence": [{"delay": 1}]},
    "scene": {"name": "Morning", "entities": {"light.hall": "on"}},
}

type _Call = Callable[..., Awaitable[dict[str, Any]]]


def _stored_in_file(domain: str, body: dict[str, Any]) -> str:
    """The domain's YAML file with ``body`` as its only item (JSON is YAML)."""
    return json.dumps({_KEY: body} if domain == "script" else [{"id": _KEY, **body}])


@dataclass
class _Item:
    """The three tools of one domain on an item stored under ``morning``."""

    hass: HomeAssistant
    domain: str
    get: _Call
    set: _Call
    remove: _Call

    @property
    def path(self) -> Path:
        return Path(self.hass.config.path(f"{self.domain}s.yaml"))

    @property
    def name_key(self) -> str:
        return "name" if self.domain == "scene" else "alias"

    def body(self, name: str = "Morning") -> dict[str, Any]:
        return {**_BODIES[self.domain], self.name_key: name}

    async def stored_name(self) -> str | None:
        """The stored item's name; None when it is gone."""
        items: Any = await self.hass.async_add_executor_job(load_yaml, self.path)
        if isinstance(items, dict):
            item = items.get(_KEY)
        else:
            item = next((i for i in items or [] if i["id"] == _KEY), None)
        return item and item[self.name_key]

    def edit_elsewhere(self) -> None:
        """Someone else saves another version of the item."""
        self.path.write_text(_stored_in_file(self.domain, self.body("Theirs")))


@pytest.fixture(params=["automation", "script", "scene"])
async def item(
    request: pytest.FixtureRequest,
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> _Item:
    monkeypatch.setattr(entity_registration, "RESOLVE_TIMEOUT", 0)
    files = {
        f"{domain}s.yaml": _stored_in_file(domain, body)
        for domain, body in _BODIES.items()
    }
    files["configuration.yaml"] = "".join(
        f"{domain}: !include {domain}s.yaml\n" for domain in _BODIES
    )
    await write_config_files(hass, files)
    await setup_from_configuration(hass, *_BODIES)
    automations = AutomationConfigTools(component_core_client)
    scripts = ConfigScriptTools(component_core_client)
    scenes = ConfigSceneTools(component_core_client)
    return {
        "automation": _Item(
            hass,
            "automation",
            automations.ha_config_get_automation,
            automations.ha_config_set_automation,
            automations.ha_config_remove_automation,
        ),
        "script": _Item(
            hass,
            "script",
            scripts.ha_config_get_script,
            scripts.ha_config_set_script,
            scripts.ha_config_remove_script,
        ),
        "scene": _Item(
            hass,
            "scene",
            scenes.ha_config_get_scene,
            scenes.ha_config_set_scene,
            scenes.ha_config_remove_scene,
        ),
    }[request.param]


async def _refused(call: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    with pytest.raises(ToolError) as exc:
        await call
    return error_body(exc)


@since_2027_1
async def test_the_hash_is_cores_own_version_of_the_stored_config(item: _Item) -> None:
    """A version read with Home Assistant's own tools is the one this takes."""
    from homeassistant.helpers.config_editor import config_hash

    editor = _MODULES[item.domain].async_get_config_editor(item.hass)

    before = await item.get(_KEY)
    assert before["config_hash"] == config_hash(await editor.async_get(_KEY))

    saved = await item.set(
        config=item.body("Evening"),
        config_hash=before["config_hash"],
        **_named(item),
    )
    assert saved["config_hash"] == config_hash(await editor.async_get(_KEY))
    assert saved["config_hash"] != before["config_hash"]


def _named(item: _Item) -> dict[str, str]:
    """The parameter that names the item in its set tool."""
    return {"entity_id" if item.domain == "automation" else f"{item.domain}_id": _KEY}


@since_2027_1
@pytest.mark.parametrize("mode", ["config", "python_transform"])
async def test_an_edit_made_after_the_tools_read_is_not_overwritten(
    item: _Item, mode: str
) -> None:
    """The item changes once the tool has read it and before Core writes: Core
    refuses the save under its lock, in its own words."""
    current = await item.get(_KEY)
    edit: dict[str, Any] = (
        {"config": item.body("Mine")}
        if mode == "config"
        else {"python_transform": f"config['{item.name_key}'] = 'Mine'"}
    )

    with on_receipt(
        item.hass,
        _EDITOR,
        lambda msg: item.edit_elsewhere(),
        when=lambda msg: msg["action"] == "save",
    ):
        body = await _refused(
            item.set(config_hash=current["config_hash"], **edit, **_named(item))
        )

    assert body["success"] is False
    assert "Read it again" in body["error"]["message"]
    assert await item.stored_name() == "Theirs"


@pytest.mark.parametrize("fresh", [True, False])
async def test_a_delete_with_a_hash_deletes_only_that_version(
    item: _Item, fresh: bool
) -> None:
    current = await item.get(_KEY)
    if not fresh:
        await item.hass.async_add_executor_job(item.edit_elsewhere)

    call = item.remove(_KEY, wait=False, config_hash=current["config_hash"])
    if fresh:
        assert (await call)["success"] is True
        assert await item.stored_name() is None
    else:
        assert "config_hash" in str((await _refused(call))["error"])
        assert await item.stored_name() == "Theirs"


@since_2027_1
async def test_a_delete_returns_the_config_it_deleted(item: _Item) -> None:
    result = await item.remove(_KEY, wait=False)

    assert result["deleted_config"][item.name_key] == "Morning"
    assert await item.stored_name() is None


async def test_a_config_core_refuses_is_its_error_and_writes_nothing(
    item: _Item,
) -> None:
    current = await item.get(_KEY)
    broken = {**item.body("Mine"), "entities": 5, "sequence": 5, "actions": 5}

    body = await _refused(
        item.set(config=broken, config_hash=current["config_hash"], **_named(item))
    )

    assert body["error"]["code"].startswith("VALIDATION_")
    assert await item.stored_name() == "Morning"


async def _break_another_file(item: _Item) -> None:
    """From now on Core refuses every reload."""
    allow_refused_reload(item.hass)
    path = Path(item.hass.config.path("configuration.yaml"))
    text = await item.hass.async_add_executor_job(path.read_text)
    broken = f"{text}sensor: !include missing.yaml\n"
    await write_config_files(item.hass, {path.name: broken})


@since_2027_1
async def test_a_save_home_assistant_could_not_load_says_so(item: _Item) -> None:
    """The entity still runs the previous version, which a plain success hid."""
    current = await item.get(_KEY)
    await _break_another_file(item)

    result = await item.set(
        config=item.body("Evening"),
        config_hash=current["config_hash"],
        **_named(item),
    )

    assert result["success"] is True
    assert "missing.yaml" in " ".join(result["warnings"])
    assert await item.stored_name() == "Evening"


@since_2027_1
@pytest.mark.parametrize(
    ("item", "act", "done"),
    [
        ("automation", "run_actions", "actions_triggered"),
        ("scene", "activate", "activated"),
    ],
    indirect=["item"],
)
async def test_what_home_assistant_could_not_load_is_not_run(
    item: _Item, act: str, done: str
) -> None:
    """A run would use the previous actions or states."""
    current = await item.get(_KEY)
    await _break_another_file(item)

    result = await item.set(
        config=item.body("Evening"),
        config_hash=current["config_hash"],
        **{act: True},
        **_named(item),
    )

    assert result[done] is False
    assert "missing.yaml" in str(result)


@since_2027_1
@pytest.mark.parametrize("item", ["script"], indirect=True)
async def test_a_key_core_refuses_is_named_as_what_failed(item: _Item) -> None:
    body = await _refused(item.set(script_id="Bad-Key", config=item.body()))

    assert body["failed_section"] == "id"


@pytest.mark.parametrize("item", ["automation", "script"], indirect=True)
@pytest.mark.parametrize("config_hash", [None, "0123456789ab"])
async def test_deleting_a_missing_item_is_not_found(
    item: _Item, config_hash: str | None
) -> None:
    """With a hash too: "it changed, read it again" has the caller read in
    circles for an item that is not stored."""
    body = await _refused(item.remove("gone", config_hash=config_hash))

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"


async def test_without_the_component_a_delete_with_a_hash_deletes_nothing(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    stored = _stored_in_file("script", _BODIES["script"])
    files = {"configuration.yaml": "script: !include scripts.yaml\n"}
    await write_config_files(hass, {**files, "scripts.yaml": stored})
    await setup_from_configuration(hass, "script")
    scripts = ConfigScriptTools(core_client)
    current = await scripts.ha_config_get_script(_KEY)

    body = await _refused(
        scripts.ha_config_remove_script(_KEY, config_hash=current["config_hash"])
    )

    assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    again = await scripts.ha_config_get_script(_KEY)
    assert again["config_hash"] == current["config_hash"]


@since_2027_1
@pytest.mark.parametrize("item", ["automation", "scene"], indirect=True)
async def test_a_write_that_acts_on_its_entity_sends_no_second_reload(
    item: _Item, component_core_client: HomeAssistantClient
) -> None:
    """Core's editor hands back the reload the save started, so the tool needs
    no reload of its own before it acts on the new entity."""
    act = {"activate": True} if item.domain == "scene" else {"enabled": False}
    current = await item.get(_KEY)

    with patch.object(
        component_core_client, "call_service", wraps=component_core_client.call_service
    ) as sent:
        await item.set(
            config=item.body("Evening"),
            config_hash=current["config_hash"],
            **act,
            **_named(item),
        )

    assert "reload" not in [call.args[1] for call in sent.await_args_list]
    if item.domain == "automation":
        state = item.hass.states.get("automation.morning")
        assert state is not None
        assert (state.name, state.state) == ("Evening", "off")
