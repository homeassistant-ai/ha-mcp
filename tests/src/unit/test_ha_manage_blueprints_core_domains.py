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

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_api import COMPONENT_INSTALL_HINT
from ha_mcp.tools.tools_blueprints import BlueprintTools

from ._blueprint_actions_core import (
    INVERTED,
    INVERTED_YAML,
    MOTION,
    PATH,
    enable_auto_backup,
    set_up_core,
    set_up_template_consumer,
    snapshot_texts,
)
from ._tool_errors import rejected_call_body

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


async def test_get_reports_why_core_could_not_load_a_blueprint(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await set_up_core(hass, {"automation/user/broken.yaml": "x: 1\n"})

    result = await _blueprints(core_client, "get", path="user/broken.yaml")

    assert result["data"]["error"]
    assert "name" not in result["data"]


async def test_a_domain_core_keeps_no_blueprints_for_lists_none_and_says_so(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core answers an empty list for any domain it has no store for, so an
    empty answer for a misspelt domain must not read as "none installed"."""
    await set_up_core(hass, {f"automation/{PATH}": MOTION})

    result = await _blueprints(core_client, "list", domain="automations")

    assert result["data"]["count"] == 0
    assert any("automations" in warning for warning in result["warnings"])


async def test_get_names_the_template_entities_built_on_the_blueprint(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_template_consumer(hass)

    result = await _blueprints(
        component_core_client, "get", domain="template", path=INVERTED
    )

    assert result["data"]["used_by"] == [_CONSUMER]
    assert "warnings" not in result


async def test_without_the_component_template_consumers_are_unknown(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Core's search refuses the template item type; that is expected, so it
    is no error in the log."""
    await set_up_template_consumer(hass, search=True)

    with caplog.at_level(logging.DEBUG, logger="ha_mcp.client.rest_client"):
        result = await _blueprints(core_client, "get", domain="template", path=INVERTED)

    assert "search/related" in caplog.text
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
