"""A webhook trigger's id never leaves the server while redact_secrets is on (#3293).

Whoever can reach Home Assistant and knows the id can run the automation the
webhook triggers. The server is the real one, called over MCP as a client calls
it; Core loads the automation from automations.yaml and records its trace
from a real request to Core's webhook view.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.typing import ClientSessionGenerator

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import REDACTED_SET

from ._automation_core import entity_id_of, load_automations_file
from ._config_writes import automation_tools
from ._real_server import build_server
from ._redaction_registry import clean_registry as clean_registry

WEBHOOK_ID = "a-webhook-id-only-its-caller-may-know"
CONFIG_ID = "webhook_demo"


def _automation(webhook_id: str = WEBHOOK_ID) -> dict[str, Any]:
    return {
        "id": CONFIG_ID,
        "alias": "Webhook demo",
        "triggers": [
            {"trigger": "webhook", "webhook_id": webhook_id, "local_only": False}
        ],
        "actions": [{"stop": "done"}],
    }


async def _load(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    items: list[dict[str, Any]],
) -> str:
    """Core loads ``items`` from automations.yaml; the entity_id of the first."""
    await automation_tools(hass, core_client, monkeypatch)
    assert await async_setup_component(hass, "webhook", {})
    await load_automations_file(hass, "automations.yaml", items)
    return entity_id_of(hass, str(items[0]["id"]))


async def _call(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    *,
    redact: bool = True,
) -> tuple[str, Any]:
    """``tool`` over MCP: the text the client reads, and the structured content."""
    monkeypatch.setenv("REDACT_SECRETS", "true" if redact else "false")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    (block,) = result.content
    return block.text, result.structured_content


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_an_automations_webhook_id_is_shown_only_with_redaction_off(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    entity_id = await _load(hass, core_client, monkeypatch, [_automation()])

    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_config_get_automation",
        {"entity_id": entity_id},
        redact=redact,
    )

    shown = REDACTED_SET if redact else WEBHOOK_ID
    assert structured["config"]["triggers"][0]["webhook_id"] == shown
    assert (WEBHOOK_ID in text) is not redact


async def test_a_short_webhook_id_is_redacted_where_it_triggers(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An id too short for the known-value scrub is still the trigger's credential."""
    entity_id = await _load(hass, core_client, monkeypatch, [_automation("hook")])

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": entity_id}
    )

    assert structured["config"]["triggers"][0]["webhook_id"] == REDACTED_SET
    assert '"hook"' not in text


async def test_a_webhook_runs_trace_carries_no_webhook_id(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_client_no_auth: ClientSessionGenerator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core puts the id in the run's trigger variables and in the trace's config."""
    entity_id = await _load(hass, core_client, monkeypatch, [_automation()])
    http = await hass_client_no_auth()
    response = await http.post(f"/api/webhook/{WEBHOOK_ID}")
    assert response.status == 200
    await hass.async_block_till_done()
    _, listing = await _call(
        core_client, monkeypatch, "ha_get_automation_traces", {"entity_id": entity_id}
    )
    (run,) = listing["traces"]

    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_get_automation_traces",
        {"entity_id": entity_id, "run_id": run["run_id"]},
    )

    assert structured["config"]["triggers"][0]["webhook_id"] == REDACTED_SET
    trigger_step = structured["trace"]["trigger/0"][0]
    assert trigger_step["changed_variables"]["trigger"]["webhook_id"] == REDACTED_SET
    assert WEBHOOK_ID not in text
    assert WEBHOOK_ID not in json.dumps(structured)


async def test_a_blueprint_input_that_becomes_a_webhook_id_is_redacted(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored config holds the id only as an input; Core's render places it."""
    blueprint = Path(hass.config.path("blueprints/automation/test/webhook.yaml"))
    await hass.async_add_executor_job(
        lambda: blueprint.parent.mkdir(parents=True, exist_ok=True)
    )
    await hass.async_add_executor_job(
        blueprint.write_text,
        "blueprint:\n"
        "  name: Webhook\n"
        "  domain: automation\n"
        "  input:\n"
        "    hook:\n"
        "      name: Hook\n"
        "triggers:\n"
        "  - trigger: webhook\n"
        "    webhook_id: !input hook\n"
        "    local_only: false\n"
        "actions:\n"
        "  - stop: done\n",
    )
    item = {
        "id": CONFIG_ID,
        "alias": "Blueprint webhook",
        "use_blueprint": {"path": "test/webhook.yaml", "input": {"hook": WEBHOOK_ID}},
    }
    entity_id = await _load(hass, core_client, monkeypatch, [item])

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": entity_id}
    )

    assert structured["config"]["use_blueprint"]["input"]["hook"] == REDACTED_SET
    assert WEBHOOK_ID not in text


async def test_every_input_is_withheld_when_the_blueprint_cannot_be_rendered(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without Core's render nothing tells which input becomes a webhook id."""
    item = {
        "id": CONFIG_ID,
        "alias": "Missing blueprint",
        "use_blueprint": {"path": "test/missing.yaml", "input": {"hook": WEBHOOK_ID}},
    }
    await automation_tools(hass, core_client, monkeypatch)
    await load_automations_file(hass, "automations.yaml", [item])

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": CONFIG_ID}
    )

    assert structured["config"]["use_blueprint"]["input"]["hook"] == REDACTED_SET
    assert any("test/missing.yaml" in w for w in structured["warnings"])
    assert WEBHOOK_ID not in text


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_a_config_carrying_a_redacted_webhook_id_is_not_written(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    """Writing back a redacted read would replace the id with the marker,
    also after redact_secrets is turned off again."""
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    entity_id = await _load(hass, core_client, monkeypatch, [_automation()])
    _, read = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": entity_id}
    )
    edited = {**read["config"], "alias": "Renamed"}
    edited.pop("category", None)

    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_config_set_automation",
        {
            "entity_id": entity_id,
            "config": edited,
            "config_hash": read["config_hash"],
            "MandatoryBPS": False,
        },
        redact=redact,
    )

    assert "triggers[0].webhook_id" in text
    stored = await core_client.get_automation_config(CONFIG_ID)
    assert stored["triggers"][0]["webhook_id"] == WEBHOOK_ID
    assert stored["alias"] == "Webhook demo"
