"""A webhook trigger's id never leaves the server while redact_secrets is on (#3293).

Whoever can reach Home Assistant and knows the id can run the automation the
webhook triggers. The server is the real one, called over MCP as a client calls
it; Core loads the automations and scripts from its YAML files, renders the
blueprints and records a trace from a real request to its webhook view.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.typing import ClientSessionGenerator

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.backup_manager import BackupManager
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import REDACTED_SET

from .._automation_core import entity_id_of, load_automations_file
from .._config_writes import automation_tools, script_tools
from .._nabu_casa import log_in_to_nabu_casa
from .._real_server import build_server
from .._redaction_registry import clean_registry as clean_registry

WEBHOOK_ID = "a-webhook-id-only-its-caller-may-know"
CONFIG_ID = "webhook_demo"
LIGHT = "light.hall_light"

_AUTOMATION_BLUEPRINT = (
    "blueprint:\n"
    "  name: Webhook\n"
    "  domain: automation\n"
    "  input:\n"
    "    hook:\n"
    "      name: Hook\n"
    "    light:\n"
    "      name: Light\n"
    "triggers:\n"
    "  - trigger: webhook\n"
    "    webhook_id: !input hook\n"
    "    local_only: false\n"
    "actions:\n"
    "  - action: light.turn_on\n"
    "    target:\n"
    "      entity_id: !input light\n"
)
_SCRIPT_BLUEPRINT = (
    "blueprint:\n"
    "  name: Wait for webhook\n"
    "  domain: script\n"
    "  input:\n"
    "    hook:\n"
    "      name: Hook\n"
    "sequence:\n"
    "  - wait_for_trigger:\n"
    "      - trigger: webhook\n"
    "        webhook_id: !input hook\n"
    "        local_only: false\n"
)


def _automation(webhook_id: str = WEBHOOK_ID) -> dict[str, Any]:
    return {
        "id": CONFIG_ID,
        "alias": "Webhook demo",
        "triggers": [
            {"trigger": "webhook", "webhook_id": webhook_id, "local_only": False}
        ],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": LIGHT}}],
    }


def _from_blueprint(path: str) -> dict[str, Any]:
    return {
        "id": CONFIG_ID,
        "alias": "Blueprint webhook",
        "use_blueprint": {"path": path, "input": {"hook": WEBHOOK_ID, "light": LIGHT}},
    }


async def _write(hass: HomeAssistant, name: str, text: str) -> None:
    path = Path(hass.config.path(name))
    await hass.async_add_executor_job(
        lambda: path.parent.mkdir(parents=True, exist_ok=True)
    )
    await hass.async_add_executor_job(path.write_text, text)


async def _load(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    items: list[dict[str, Any]],
) -> str:
    """Core loads ``items`` from automations.yaml; the entity_id of the first.

    Scripts are set up as well, as on every install: Core then keeps
    blueprints for both domains.
    """
    await automation_tools(hass, core_client, monkeypatch)
    assert await async_setup_component(hass, "script", {})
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
    refused: bool = False,
) -> tuple[str, Any]:
    """``tool`` over MCP: the text the client reads, and the structured content.

    The call must fail as an MCP error exactly when ``refused``.
    """
    monkeypatch.setenv("REDACT_SECRETS", "true" if redact else "false")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    (block,) = result.content
    assert result.is_error is refused, block.text
    return block.text, result.structured_content


async def _stored(core_client: HomeAssistantClient) -> dict[str, Any]:
    return await core_client.get_automation_config(CONFIG_ID)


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


async def test_a_webhook_id_named_like_an_entity_leaves_the_entity_readable(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """People pick readable ids; only the trigger's own field is the credential."""
    hass.states.async_set(LIGHT, "on")
    entity_id = await _load(hass, core_client, monkeypatch, [_automation("hall_light")])

    _, read = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": entity_id}
    )
    _, state = await _call(
        core_client, monkeypatch, "ha_get_state", {"entity_id": LIGHT}
    )

    assert read["config"]["triggers"][0]["webhook_id"] == REDACTED_SET
    assert read["config"]["actions"][0]["target"]["entity_id"] == LIGHT
    assert state["data"]["entity_id"] == LIGHT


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


async def test_only_the_blueprint_input_that_becomes_a_webhook_id_is_redacted(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored config holds the id only as an input; Core's render places it."""
    await _write(hass, "blueprints/automation/test/webhook.yaml", _AUTOMATION_BLUEPRINT)
    entity_id = await _load(
        hass, core_client, monkeypatch, [_from_blueprint("test/webhook.yaml")]
    )

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": entity_id}
    )

    assert structured["config"]["use_blueprint"]["input"] == {
        "hook": REDACTED_SET,
        "light": LIGHT,
    }
    assert not any("test/webhook.yaml" in w for w in structured.get("warnings", []))
    assert WEBHOOK_ID not in text


@pytest.mark.parametrize(
    ("webhook_id", "light"),
    [('"{{ hook }}"', LIGHT), ("!input light", "{{ hook }}")],
    ids=["written in the blueprint", "given as another input"],
)
async def test_inputs_are_withheld_when_a_template_builds_the_webhook_id(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    webhook_id: str,
    light: str,
) -> None:
    """Core's render leaves the template in place, so it does not show which
    input the id comes from."""
    templated = _AUTOMATION_BLUEPRINT.replace(
        "triggers:\n", "trigger_variables:\n  hook: !input hook\ntriggers:\n"
    ).replace("webhook_id: !input hook", f"webhook_id: {webhook_id}")
    await _write(hass, "blueprints/automation/test/webhook.yaml", templated)
    item = _from_blueprint("test/webhook.yaml")
    item["use_blueprint"]["input"]["light"] = light
    await _load(hass, core_client, monkeypatch, [item])

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": CONFIG_ID}
    )

    assert structured["config"]["use_blueprint"]["input"] == {
        "hook": REDACTED_SET,
        "light": REDACTED_SET,
    }
    assert any("test/webhook.yaml" in w for w in structured["warnings"])
    assert WEBHOOK_ID not in text


@pytest.mark.parametrize(
    "webhook_id",
    ['"hook_{{ pin }}"', "!input pin"],
    ids=["built by a template", "used as it is"],
)
async def test_a_number_that_becomes_the_webhook_id_is_withheld(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    webhook_id: str,
) -> None:
    """Withholding only the text inputs would leave the pin that is the credential."""
    await _write(
        hass,
        "blueprints/automation/test/pin.yaml",
        "blueprint:\n"
        "  name: Pin\n"
        "  domain: automation\n"
        "  input:\n"
        "    pin:\n"
        "      name: Pin\n"
        "trigger_variables:\n"
        "  pin: !input pin\n"
        "triggers:\n"
        "  - trigger: webhook\n"
        f"    webhook_id: {webhook_id}\n"
        "    local_only: false\n"
        "actions:\n"
        "  - stop: done\n",
    )
    item = {
        "id": CONFIG_ID,
        "alias": "Pin webhook",
        "use_blueprint": {"path": "test/pin.yaml", "input": {"pin": 12345678}},
    }
    entity_id = await _load(hass, core_client, monkeypatch, [item])

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": entity_id}
    )

    assert structured["config"]["use_blueprint"]["input"] == {"pin": REDACTED_SET}
    assert any("test/pin.yaml" in w for w in structured["warnings"])
    assert "12345678" not in text


async def test_a_script_blueprints_webhook_input_is_redacted(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A script waits for a webhook the same way an automation is triggered by one."""
    await _write(hass, "blueprints/script/test/hook.yaml", _SCRIPT_BLUEPRINT)
    await script_tools(hass, core_client, monkeypatch)
    assert await async_setup_component(hass, "webhook", {})
    script = {
        "use_blueprint": {"path": "test/hook.yaml", "input": {"hook": WEBHOOK_ID}}
    }
    await _write(hass, "scripts.yaml", json.dumps({"wait_for_hook": script}))
    await hass.services.async_call("script", "reload", blocking=True)

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_script", {"script_id": "wait_for_hook"}
    )

    assert structured["config"]["use_blueprint"]["input"]["hook"] == REDACTED_SET
    assert WEBHOOK_ID not in text


async def test_inputs_of_a_blueprint_core_cannot_render_are_withheld_in_that_answer_only(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing tells which input becomes a webhook id, and most are entity ids
    that later answers must still show."""
    hass.states.async_set(LIGHT, "on")
    await automation_tools(hass, core_client, monkeypatch)
    await load_automations_file(
        hass, "automations.yaml", [_from_blueprint("test/missing.yaml")]
    )

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": CONFIG_ID}
    )
    _, state = await _call(
        core_client, monkeypatch, "ha_get_state", {"entity_id": LIGHT}
    )

    assert structured["config"]["use_blueprint"]["input"] == {
        "hook": REDACTED_SET,
        "light": REDACTED_SET,
    }
    assert any("test/missing.yaml" in w for w in structured["warnings"])
    assert WEBHOOK_ID not in text
    assert state["data"]["entity_id"] == LIGHT


async def test_a_blueprint_that_renders_only_in_another_domain_is_not_trusted(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A script blueprint at the same path says nothing about the automation's inputs."""
    await _write(
        hass,
        "blueprints/automation/test/webhook.yaml",
        _AUTOMATION_BLUEPRINT.replace("    light:\n", "    light:\n    added:\n"),
    )
    await _write(hass, "blueprints/script/test/webhook.yaml", _SCRIPT_BLUEPRINT)
    assert await async_setup_component(hass, "script", {})
    await automation_tools(hass, core_client, monkeypatch)
    await load_automations_file(
        hass, "automations.yaml", [_from_blueprint("test/webhook.yaml")]
    )

    text, structured = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": CONFIG_ID}
    )

    assert structured["config"]["use_blueprint"]["input"]["hook"] == REDACTED_SET
    assert any("test/webhook.yaml" in w for w in structured["warnings"])
    assert WEBHOOK_ID not in text


async def test_code_mode_reads_a_stored_config_with_the_id_already_redacted(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its code can return the id alone, where no trigger names it any more."""
    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")
    monkeypatch.setenv("ENABLE_CODE_MODE", "true")
    await _load(hass, core_client, monkeypatch, [_automation()])
    code = (
        f'stored = await api_get("config/automation/config/{CONFIG_ID}")\n'
        'stored["triggers"][0]["webhook_id"]'
    )

    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_manage_custom_tool",
        {"code": code, "justification": "unit test"},
    )

    assert structured["data"]["result"] == REDACTED_SET
    assert WEBHOOK_ID not in text


async def _edited_with_a_backup(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    backups: Path,
    item: dict[str, Any],
    **edit: Any,
) -> str:
    """Core loads ``item``, the automation tool edits it, and the name of the
    backup that edit took."""
    monkeypatch.setenv("ENABLE_AUTO_BACKUP", "true")
    monkeypatch.setenv("HAMCP_BACKUP_DIR", str(backups))
    await _write(hass, "blueprints/automation/test/webhook.yaml", _AUTOMATION_BLUEPRINT)
    entity_id = await _load(hass, core_client, monkeypatch, [item])
    _, read = await _call(
        core_client,
        monkeypatch,
        "ha_config_get_automation",
        {"entity_id": entity_id, "hash_only": True},
    )
    await _call(
        core_client,
        monkeypatch,
        "ha_config_set_automation",
        {
            "entity_id": entity_id,
            "config_hash": read["config_hash"],
            "MandatoryBPS": False,
            **edit,
        },
    )
    _, listed = await _call(
        core_client,
        monkeypatch,
        "ha_manage_backup",
        {"scope": "edits", "action": "list"},
    )
    (backup,) = listed["data"]["backups"]
    return str(backup["name"])


@pytest.mark.parametrize(
    ("item", "key", "changed", "redact", "reads"),
    [
        (
            _automation(),
            "['triggers'][0]['webhook_id']",
            "/triggers/0/webhook_id",
            True,
            1,
        ),
        (
            _from_blueprint("test/webhook.yaml"),
            "['use_blueprint']['input']['hook']",
            "/use_blueprint/input/hook",
            True,
            2,
        ),
        (
            _from_blueprint("test/webhook.yaml"),
            "['use_blueprint']['input']['hook']",
            "/use_blueprint/input/hook",
            False,
            1,
        ),
        (
            {**_automation("{{ hook }}"), "trigger_variables": {"hook": WEBHOOK_ID}},
            "['trigger_variables']['hook']",
            "/trigger_variables/hook",
            True,
            2,
        ),
    ],
    ids=[
        "a trigger's id",
        "a blueprint input",
        "a blueprint input, redaction off",
        "a variable a template reads the id from",
    ],
)
async def test_an_edit_backups_diff_carries_no_webhook_id(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    item: dict[str, Any],
    key: str,
    changed: str,
    redact: bool,
    reads: int,
) -> None:
    """The diff names the backed-up id as the value a restore would put back.

    The configs are read a second time only to tell which blueprint input is a
    webhook id, so not with redaction off or for a diff without such an input.
    """
    backup = await _edited_with_a_backup(
        hass,
        core_client,
        monkeypatch,
        tmp_path / "backups",
        item,
        python_transform=f"config{key} = 'the-new-id'",
    )

    with patch.object(
        BackupManager,
        "snapshot_comparison",
        autospec=True,
        side_effect=BackupManager.snapshot_comparison,
    ) as comparison:
        text, diff = await _call(
            core_client,
            monkeypatch,
            "ha_manage_backup",
            {"scope": "edits", "action": "diff", "backup_name": backup},
            redact=redact,
        )

    assert [op["path"] for op in diff["data"]["patch"]] == [changed]
    assert (WEBHOOK_ID in text) is not redact
    assert comparison.await_count == reads


async def test_a_diff_whose_blueprint_no_longer_renders_withholds_its_inputs_and_says_why(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Which blueprint the backup was built from stays readable."""
    backup = await _edited_with_a_backup(
        hass,
        component_core_client,
        monkeypatch,
        tmp_path / "backups",
        _from_blueprint("test/webhook.yaml"),
        take_control_of_blueprint=True,
    )
    await _write(
        hass,
        "blueprints/automation/test/webhook.yaml",
        _AUTOMATION_BLUEPRINT.replace("    light:\n", "    light:\n    added:\n"),
    )
    await hass.services.async_call("automation", "reload", blocking=True)

    text, diff = await _call(
        component_core_client,
        monkeypatch,
        "ha_manage_backup",
        {"scope": "edits", "action": "diff", "backup_name": backup},
    )

    (restored,) = [
        op["value"] for op in diff["data"]["patch"] if op["path"] == "/use_blueprint"
    ]
    assert restored == {
        "path": "test/webhook.yaml",
        "input": {"hook": REDACTED_SET, "light": REDACTED_SET},
    }
    assert any("test/webhook.yaml" in w for w in diff["warnings"])
    assert WEBHOOK_ID not in text


async def test_a_diff_is_still_returned_when_its_configs_cannot_be_read_again(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The diff is complete by then; only which input is a webhook id is unknown."""
    backup = await _edited_with_a_backup(
        hass,
        core_client,
        monkeypatch,
        tmp_path / "backups",
        _from_blueprint("test/webhook.yaml"),
        python_transform="config['use_blueprint']['input']['hook'] = 'the-new-id'",
    )
    compare = BackupManager.snapshot_comparison
    reads = 0

    async def second_read_fails(manager: BackupManager, name: str) -> Any:
        nonlocal reads
        reads += 1
        if reads > 1:
            raise OSError("the backup directory went away")
        return await compare(manager, name)

    with patch.object(BackupManager, "snapshot_comparison", second_read_fails):
        text, diff = await _call(
            core_client,
            monkeypatch,
            "ha_manage_backup",
            {"scope": "edits", "action": "diff", "backup_name": backup},
        )

    assert [op["value"] for op in diff["data"]["patch"]] == [REDACTED_SET]
    assert any("could not be read" in w for w in diff["warnings"])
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
        refused=True,
    )

    assert "triggers[0].webhook_id" in text
    assert await _stored(core_client) == _automation()


@pytest.mark.parametrize(
    ("transform", "written"),
    [
        ("config['alias'] = 'Renamed'", True),
        ("config['triggers'][0]['webhook_id'] = '<redacted: set>'", False),
        (
            (
                "config['triggers'] = "
                "({'trigger': 'webhook', 'webhook_id': '<redacted: set>'},)"
            ),
            False,
        ),
    ],
    ids=["an edit elsewhere", "the marker itself", "the marker in a tuple"],
)
async def test_python_transform_edits_a_webhook_automation_but_writes_no_marker(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    transform: str,
    written: bool,
) -> None:
    """It is the one way to edit an automation whose read is redacted, so its
    refusal must not send the caller back to python_transform."""
    entity_id = await _load(hass, core_client, monkeypatch, [_automation()])
    _, read = await _call(
        core_client,
        monkeypatch,
        "ha_config_get_automation",
        {"entity_id": entity_id, "hash_only": True},
    )

    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_config_set_automation",
        {
            "entity_id": entity_id,
            "config_hash": read["config_hash"],
            "python_transform": transform,
            "MandatoryBPS": False,
        },
        refused=not written,
    )

    stored = await _stored(core_client)
    assert stored["triggers"][0]["webhook_id"] == WEBHOOK_ID
    assert (stored["alias"] == "Renamed") is written
    assert ("triggers[0].webhook_id" in text) is not written
    assert "Edit the stored config with python_transform" not in text


async def test_a_script_config_carrying_a_redacted_webhook_id_is_not_written(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await script_tools(hass, core_client, monkeypatch)
    wait = {"trigger": "webhook", "webhook_id": REDACTED_SET}

    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_config_set_script",
        {
            "script_id": "wait_for_hook",
            "config": {"alias": "Wait", "sequence": [{"wait_for_trigger": [wait]}]},
            "MandatoryBPS": False,
        },
        refused=True,
    )

    assert "sequence[0].wait_for_trigger[0].webhook_id" in text
    assert hass.states.get("script.wait_for_hook") is None


async def test_a_config_breaking_two_rules_is_told_both(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One round trip each would make the caller fix the list, then be refused again."""
    await script_tools(hass, core_client, monkeypatch)
    wait = {"trigger": "webhook", "webhook_id": REDACTED_SET}

    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_config_set_script",
        {
            "script_id": "two_problems",
            "config": {
                "alias": "Two problems",
                "sequence": {"item": {"wait_for_trigger": [wait]}},
            },
            "MandatoryBPS": False,
        },
        refused=True,
    )

    assert "sequence.item.wait_for_trigger[0].webhook_id" in text
    assert "'sequence' as {" in text


async def test_cores_list_of_registered_webhooks_carries_no_webhook_id(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``webhook/list`` names every enabled automation's webhook id in one reply."""
    await _load(hass, core_client, monkeypatch, [_automation()])

    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_call_service",
        {"ws_command": "webhook/list", "data": {}},
    )

    assert [hook["webhook_id"] for hook in structured["result"]] == [REDACTED_SET]
    assert WEBHOOK_ID not in text


async def test_home_assistant_clouds_links_to_webhooks_are_withheld(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``cloud/status`` lists each webhook Nabu Casa forwards to, by its id, with
    the public URL that runs it."""
    from homeassistant.components.cloud.const import DATA_CLOUD

    url = "https://hooks.nabu.casa/a-public-link-that-runs-the-webhook"
    # The account data reads the exposed entities, which this integration owns.
    assert await async_setup_component(hass, "homeassistant", {})
    await log_in_to_nabu_casa(hass, hass_storage, "https://abc.ui.nabu.casa")
    await hass.data[DATA_CLOUD].client.async_cloudhooks_update(
        {
            WEBHOOK_ID: {
                "webhook_id": WEBHOOK_ID,
                "cloudhook_id": "a-cloudhook-id",
                "cloudhook_url": url,
                "managed": True,
            }
        }
    )

    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_call_service",
        {"ws_command": "cloud/status", "data": {}},
    )

    assert structured["result"]["prefs"]["cloudhooks"] == REDACTED_SET
    assert structured["result"]["logged_in"] is True
    assert WEBHOOK_ID not in text
    assert url not in text


async def test_the_variable_a_template_reads_the_webhook_id_from_is_withheld(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_client_no_auth: ClientSessionGenerator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The id then sits in the trigger variables, in the config and in a run's trace."""
    item = _automation("{{ hook }}")
    item["trigger_variables"] = {"hook": WEBHOOK_ID}
    entity_id = await _load(hass, core_client, monkeypatch, [item])
    http = await hass_client_no_auth()
    assert (await http.post(f"/api/webhook/{WEBHOOK_ID}")).status == 200
    await hass.async_block_till_done()

    config_text, read = await _call(
        core_client, monkeypatch, "ha_config_get_automation", {"entity_id": entity_id}
    )
    _, listing = await _call(
        core_client, monkeypatch, "ha_get_automation_traces", {"entity_id": entity_id}
    )
    (run,) = listing["traces"]
    trace_text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_get_automation_traces",
        {"entity_id": entity_id, "run_id": run["run_id"]},
    )

    assert read["config"]["trigger_variables"] == {"hook": REDACTED_SET}
    assert any("trigger variables" in w for w in read["warnings"])
    assert WEBHOOK_ID not in config_text
    assert WEBHOOK_ID not in trace_text


async def test_python_transform_keeps_placeholder_text_the_stored_config_holds(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An automation whose own text reads like a placeholder must stay editable."""
    item = _automation()
    item["description"] = "token=<redacted>"
    entity_id = await _load(hass, core_client, monkeypatch, [item])
    _, read = await _call(
        core_client,
        monkeypatch,
        "ha_config_get_automation",
        {"entity_id": entity_id, "hash_only": True},
        redact=False,
    )

    await _call(
        core_client,
        monkeypatch,
        "ha_config_set_automation",
        {
            "entity_id": entity_id,
            "config_hash": read["config_hash"],
            "python_transform": "config['alias'] = 'Renamed'",
            "MandatoryBPS": False,
        },
        redact=False,
    )

    assert (await _stored(core_client))["alias"] == "Renamed"
