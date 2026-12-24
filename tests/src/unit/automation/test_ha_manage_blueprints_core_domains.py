"""``ha_manage_blueprints`` serves every blueprint domain Core has, on real Core.

Core keeps blueprints for each integration that registers a store (automation,
script and template today), and its ``blueprint/list`` answers an empty result
for any other domain. The template blueprint is a file Core's ``template``
integration loads from the test's config directory, and a template entity built
on it is set up from configuration, so Core's own lookup names the consumer.
``search/related`` has no lookup for template blueprints; the component's
``blueprint_consumers`` answers instead.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import blueprint_sources
from ha_mcp.tools.backup_on_demand import capture_on_demand
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.tools_blueprints import BlueprintTools

from .._switched_states import set_up_call_action
from .._tool_errors import rejected_call_body
from ._blueprint_actions_core import (
    INVERTED,
    INVERTED_YAML,
    MOTION,
    PATH,
    enable_auto_backup,
    frames,
    set_up_core,
    set_up_template_consumer,
    snapshot_texts,
)

_CONSUMER = "binary_sensor.door_closed"


async def _blueprints(
    client: HomeAssistantClient, action: str, **params: Any
) -> dict[str, Any]:
    result: dict[str, Any] = await BlueprintTools(client).ha_manage_blueprints(
        action=action, **params
    )
    return result


async def test_a_template_blueprint_is_listed_with_its_own_name(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await set_up_template_consumer(hass)

    result = await _blueprints(core_client, "list", domain="template")

    assert {"path": INVERTED, "name": "Inverted"}.items() <= next(
        row for row in result["data"]["blueprints"] if row["path"] == INVERTED
    ).items()


async def test_a_blueprint_core_could_not_load_is_listed_with_its_error(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Dropping it would hide the one file the user has to repair."""
    await set_up_core(
        hass, {f"automation/{PATH}": MOTION, "automation/user/broken.yaml": "x: 1\n"}
    )

    result = await _blueprints(core_client, "list", domain="automation")

    rows = {row["path"]: row for row in result["data"]["blueprints"]}
    assert rows[PATH]["name"] == "Motion Light"
    assert "error" not in rows[PATH]
    assert rows["user/broken.yaml"]["error"]
    assert "warnings" not in result


async def test_core_metadata_is_forwarded_as_sent(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """No key is picked or added: ``homeassistant`` is listed where Core has
    it and absent where Core has none; ``list`` leaves out only ``input``."""
    pinned = MOTION.replace(
        "  domain: automation\n",
        "  domain: automation\n  homeassistant:\n    min_version: 2024.1.0\n",
        1,
    )
    await set_up_core(
        hass, {f"automation/{PATH}": MOTION, "automation/user/pinned.yaml": pinned}
    )

    listing = await _blueprints(core_client, "list", domain="automation")
    got = await _blueprints(core_client, "get", path=PATH)

    rows = {row["path"]: row for row in listing["data"]["blueprints"]}
    assert rows["user/pinned.yaml"]["homeassistant"] == {"min_version": "2024.1.0"}
    assert "input" not in rows[PATH]
    assert "homeassistant" not in got["data"]["metadata"]
    assert got["data"]["metadata"]["input"]["motion_sensor"]["name"] == "Motion Sensor"


async def test_get_reports_why_core_could_not_load_a_blueprint(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await set_up_core(hass, {"automation/user/broken.yaml": "x: 1\n"})

    result = await _blueprints(core_client, "get", path="user/broken.yaml")

    assert result["data"]["error"]
    assert "metadata" not in result["data"]


async def test_without_the_component_core_refuses_to_list_a_misspelt_domain(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core lists nothing for a domain it has no store for; its refusal keeps
    that from reading as "none installed"."""
    await set_up_core(hass, {f"automation/{PATH}": MOTION})

    body = await rejected_call_body(
        _blueprints(core_client, "list", domain="automations")
    )

    assert "Unsupported domain" in body["error"]["message"]


@pytest.mark.parametrize(
    "params",
    [
        {"action": "list"},
        {"action": "get", "path": PATH},
        {"action": "delete", "path": PATH, "confirm": True},
        {"action": "save", "path": PATH, "yaml": MOTION},
        {"action": "substitute", "path": PATH},
    ],
    ids=lambda params: params["action"],
)
# An empty domain is no omitted one: even ``list`` refuses it.
@pytest.mark.parametrize("domain", ["automations", ""], ids=["misspelt", "empty"])
async def test_a_domain_core_keeps_no_blueprints_for_is_refused_by_core(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    sent: AsyncMock,
    params: dict[str, Any],
    domain: str,
) -> None:
    await set_up_core(hass, {f"automation/{PATH}": MOTION})

    body = await rejected_call_body(
        _blueprints(component_core_client, domain=domain, **params)
    )

    assert "Unsupported domain" in body["error"]["message"]
    assert not frames(sent, "blueprint/delete")


@pytest.mark.parametrize(
    "params",
    [
        {"action": "delete", "path": PATH, "confirm": True},
        {"action": "save", "path": PATH, "yaml": MOTION, "overwrite": True},
    ],
    ids=lambda params: params["action"],
)
# An empty domain is refused too; the snapshot would file it under automation.
@pytest.mark.parametrize("domain", ["automations", ""], ids=["misspelt", "empty"])
async def test_a_refused_domain_leaves_no_snapshot_behind(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    params: dict[str, Any],
    domain: str,
) -> None:
    # A file in a folder Core keeps no store for, which the embedded server's
    # own read would serve to a snapshot.
    await set_up_core(
        hass, {f"automation/{PATH}": MOTION, f"automations/{PATH}": MOTION}
    )
    monkeypatch.setattr(
        blueprint_sources, "get_embedded_config_dir", lambda: hass.config.config_dir
    )
    manager = enable_auto_backup(monkeypatch, tmp_path, component_core_client)

    body = await rejected_call_body(
        _blueprints(component_core_client, domain=domain, **params)
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert snapshot_texts(manager, f"blueprint_{domain or 'automation'}", PATH) == []


async def test_an_explicit_backup_of_a_refused_domain_is_refused_as_such(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    await set_up_core(
        hass, {f"automation/{PATH}": MOTION, f"automations/{PATH}": MOTION}
    )
    monkeypatch.setattr(
        blueprint_sources, "get_embedded_config_dir", lambda: hass.config.config_dir
    )
    manager = enable_auto_backup(monkeypatch, tmp_path, component_core_client)

    body = await rejected_call_body(
        capture_on_demand(manager, "blueprint_automations", PATH)
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert snapshot_texts(manager, "blueprint_automations", PATH) == []


async def test_an_empty_list_for_a_domain_core_keeps_is_no_warning(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A file in the script folder that is no blueprint keeps Core from copying
    # its bundled script blueprints there, so the store is empty.
    await set_up_core(
        hass, {f"automation/{PATH}": MOTION, "script/README.txt": "no blueprint"}
    )

    result = await _blueprints(component_core_client, "list", domain="script")

    assert result["data"]["count"] == 0
    assert "warnings" not in result
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("ha_mcp") and r.levelno >= logging.ERROR
    ]


@pytest.mark.parametrize(
    "params",
    [{"action": "get"}, {"action": "delete", "confirm": True}],
    ids=lambda params: params["action"],
)
async def test_without_the_component_core_refuses_a_misspelt_domain(
    hass: HomeAssistant, core_client: HomeAssistantClient, params: dict[str, Any]
) -> None:
    await set_up_core(hass, {f"automation/{PATH}": MOTION})

    body = await rejected_call_body(
        _blueprints(core_client, domain="automations", path=PATH, **params)
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "Unsupported domain" in body["error"]["message"]


async def _delete_by_another_spelling(
    client: HomeAssistantClient,
) -> dict[str, Any]:
    """Core's delete opens the file under any spelling of its path, and then
    does not see that the blueprint is in use."""
    body: dict[str, Any] = await rejected_call_body(
        _blueprints(
            client,
            "delete",
            domain="automation",
            path=PATH.replace("/", "//"),
            confirm=True,
        )
    )
    return body


async def test_another_spelling_of_a_path_deletes_nothing(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, sent: AsyncMock
) -> None:
    await set_up_core(hass, {f"automation/{PATH}": MOTION})
    await set_up_call_action(hass)

    body = await _delete_by_another_spelling(component_core_client)

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert 'action="list"' in body["error"]["suggestion"]
    assert not frames(sent, "blueprint/delete")


async def test_without_the_component_another_spelling_of_a_path_deletes_nothing(
    hass: HomeAssistant, core_client: HomeAssistantClient, sent: AsyncMock
) -> None:
    await set_up_core(hass, {f"automation/{PATH}": MOTION})

    body = await _delete_by_another_spelling(core_client)

    assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert not frames(sent, "blueprint/delete")


async def test_without_the_component_a_blueprint_missing_from_a_listed_domain_blames_only_the_path(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await set_up_core(hass, {f"automation/{PATH}": MOTION})

    body = await rejected_call_body(
        _blueprints(core_client, "get", domain="automation", path="user/nope.yaml")
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert not any(COMPONENT_INSTALL_HINT in s for s in body["error"]["suggestions"])


async def test_without_the_component_core_refuses_to_render_from_a_misspelt_domain(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await set_up_core(hass, {f"automation/{PATH}": MOTION})

    body = await rejected_call_body(
        _blueprints(core_client, "substitute", domain="automations", path=PATH)
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "Unsupported domain" in body["error"]["message"]
    assert not [
        s for s in body["error"]["suggestions"] if "logs" in s or "selectors" in s
    ]


async def test_get_names_the_template_entities_built_on_the_blueprint(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_template_consumer(hass)

    result = await _blueprints(
        component_core_client, "get", domain="template", path=INVERTED
    )

    loaded = await hass.data["blueprint"]["template"].async_get_blueprint(INVERTED)
    data = result["data"]
    assert (data["yaml"], data["yaml_source"]) == (loaded.yaml(), "core")
    assert data["used_by"] == [_CONSUMER]
    assert "warnings" not in result


async def test_without_the_component_template_consumers_are_unknown(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    sent: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Core's search refuses the template item type; that is expected, so it
    is no error in the log."""
    await set_up_template_consumer(hass, search=True)

    result = await _blueprints(core_client, "get", domain="template", path=INVERTED)

    assert frames(sent, "search/related")[0]["item_type"] == "template_blueprint"
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("ha_mcp") and r.levelno >= logging.ERROR
    ]

    assert "used_by" not in result["data"]
    assert any(COMPONENT_INSTALL_HINT in warning for warning in result["warnings"])


async def test_a_refused_template_delete_names_its_consumers_and_no_missing_tool(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """HA-MCP has no ha_config_set_template or ha_config_remove_template, so
    the remedy must not name them."""
    await set_up_template_consumer(hass)

    body = await rejected_call_body(
        _blueprints(
            component_core_client,
            "delete",
            domain="template",
            path=INVERTED,
            confirm=True,
        )
    )

    joined = " ".join(body["error"]["suggestions"])
    assert body["error"]["code"] == "RESOURCE_LOCKED"
    assert body["in_use_by"] == [_CONSUMER]
    assert "ha_config_remove_template" not in joined
    assert "ha_config_set_template" not in joined
    assert 'ha_reload_core(target="template")' in joined


async def test_a_refused_template_delete_without_the_component_says_to_install_it(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core still refuses; only the component can name a template consumer."""
    await set_up_template_consumer(hass, search=True)

    body = await rejected_call_body(
        _blueprints(
            core_client, "delete", domain="template", path=INVERTED, confirm=True
        )
    )

    assert body["error"]["code"] == "RESOURCE_LOCKED"
    assert any(COMPONENT_INSTALL_HINT in s for s in body["error"]["suggestions"])


async def test_overwriting_a_template_blueprint_snapshots_it_first(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    await set_up_template_consumer(hass)
    manager = enable_auto_backup(monkeypatch, tmp_path, component_core_client)

    saved = await _blueprints(
        component_core_client,
        "save",
        domain="template",
        path=INVERTED,
        yaml=INVERTED_YAML.replace("name: Inverted", "name: Inverted v2", 1),
        overwrite=True,
    )

    assert snapshot_texts(manager, "blueprint_template", INVERTED) == [INVERTED_YAML]
    # The component answered the compatibility check, so nothing is unchecked.
    assert "warnings" not in saved


async def test_list_without_a_domain_lists_every_store_core_keeps(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The stores Core's own ``blueprint__list_blueprints`` walks without a
    domain."""
    await set_up_core(
        hass, {f"automation/{PATH}": MOTION, "automation/user/second.yaml": MOTION}
    )
    await set_up_template_consumer(hass)

    result = await _blueprints(component_core_client, "list")

    data = result["data"]
    assert data["domains"] == sorted(hass.data["blueprint"])
    rows = {(row["domain"], row["path"]) for row in data["blueprints"]}
    expected = {("automation", PATH), ("automation", "user/second.yaml")}
    assert expected | {("template", INVERTED)} <= rows
    # Two automation rows: the count is the rows', never the stores'.
    assert data["count"] == len(data["blueprints"]) > len(data["domains"])
    assert "warnings" not in result


async def test_without_the_component_a_list_without_a_domain_says_only_automation_was_read(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await set_up_core(hass, {f"automation/{PATH}": MOTION})
    await set_up_template_consumer(hass)

    result = await _blueprints(core_client, "list")

    assert result["data"]["domains"] == ["automation"]
    assert {row["domain"] for row in result["data"]["blueprints"]} == {"automation"}
    [warning] = result["warnings"]
    assert "domain" in warning
    assert COMPONENT_INSTALL_HINT in warning


async def test_an_omitted_domain_deletes_from_the_automation_store(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An omitted domain reaches the tool as an explicit ``None``, as FastMCP
    passes it; the snapshot's domain check must read it as automation, not
    refuse it."""
    await set_up_core(hass, {f"automation/{PATH}": MOTION})
    manager = enable_auto_backup(monkeypatch, tmp_path, component_core_client)

    result = await _blueprints(
        component_core_client, "delete", domain=None, path=PATH, confirm=True
    )

    assert result["success"]
    assert snapshot_texts(manager, "blueprint_automation", PATH) == [MOTION]
