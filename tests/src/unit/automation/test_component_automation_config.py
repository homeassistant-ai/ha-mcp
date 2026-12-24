"""ha_mcp_tools/automation_config: Core's automation validator, descriptions and lookup.

The component runs in a real ``hass``. Automations load from the test's own
``automations.yaml``, so the registry rows, the loaded entities and the repair
issue of an automation that fails validation are the ones Core makes. A Core
build that lacks a part is the real module with that attribute removed.
"""

from __future__ import annotations

import copy
import importlib
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import probatio
import pytest
from homeassistant.components import automation as automation_core
from homeassistant.components.automation import config as automation_core_config
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition, trigger
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util.yaml import dump
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools import automation_config

from .._component_core import ws_call, ws_result
from .._config_dir_yaml import setup_from_configuration, write_config_files

MORNING = "automation.morning"
_BLUEPRINT_PATH = "ha_mcp_test/motion_light.yaml"
_BLUEPRINT = """\
blueprint:
  name: Motion light
  domain: automation
  input:
    motion:
      selector: {entity: {}}
    target:
      selector: {target: {}}
triggers:
  - trigger: state
    entity_id: !input motion
actions:
  - action: light.turn_on
    target: !input target
"""
# A working blueprint automation whose target names one of each reference.
_MORNING: dict[str, Any] = {
    "id": "1700",
    "alias": "morning",
    "use_blueprint": {
        "path": _BLUEPRINT_PATH,
        "input": {
            "motion": "light.porch",
            "target": {
                "entity_id": ["light.porch", "light.hall"],
                "device_id": "d1",
                "floor_id": "f1",
                "label_id": ["l2", "l1"],
            },
        },
    },
}
_BAD_TRIGGER: dict[str, Any] = {
    "id": "1700",
    "alias": "morning",
    "triggers": [{"trigger": "stat"}],
    "actions": [],
}


async def _load(hass: HomeAssistant, *automations: dict[str, Any]) -> None:
    """Load ``automations`` the way Core loads ``automations.yaml`` at start."""
    await write_config_files(
        hass,
        {
            f"blueprints/automation/{_BLUEPRINT_PATH}": _BLUEPRINT,
            "automations.yaml": dump(list(automations)),
            "configuration.yaml": "automation: !include automations.yaml\n",
        },
    )
    await setup_from_configuration(hass, "automation")


async def _command(client: MockHAClientWebSocket, **fields: Any) -> dict[str, Any]:
    result: dict[str, Any] = await ws_result(
        client, "ha_mcp_tools/automation_config", **fields
    )
    return result


def _bridge_failed(caplog: pytest.LogCaptureFixture) -> bool:
    """Whether the component's catch-all for an unexpected failure ran."""
    return any(r.name == automation_config.__name__ for r in caplog.records)


# --- validate -------------------------------------------------------------------


async def test_valid_config_reports_ok(component_ws: MockHAClientWebSocket) -> None:
    got = await _command(
        component_ws, action="validate", config={"triggers": [], "actions": []}
    )
    assert got == {"status": "ok", "error": None}


async def test_validation_reports_what_cores_repair_issue_says(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A proposal gets the failed section and text the user would see in the
    repair issue once the automation is saved and loaded."""
    await _load(hass, _BAD_TRIGGER)
    issue = issue_registry.async_get_issue(
        "automation", f"{MORNING}_validation_failed_triggers"
    )
    assert issue is not None
    assert issue.translation_placeholders is not None

    got = await _command(component_ws, action="validate", config=_BAD_TRIGGER)

    # Core 2026.12 also lists each error with its path (tested below).
    assert {key: got[key] for key in ("status", "error")} == {
        "status": "failed_triggers",
        "error": issue.translation_placeholders["error"],
    }


async def test_a_failed_config_lists_every_error_with_its_path(
    component_ws: MockHAClientWebSocket,
) -> None:
    """Two broken actions, one nested in a choose: each error comes back with
    its path in the config, as Core's config view lists them."""
    config = {
        "triggers": [{"trigger": "event", "event_type": "x"}],
        "actions": [
            {"delay": "not a time"},
            {"choose": [{"conditions": [], "sequence": [{"delay": "nope"}]}]},
        ],
    }

    got = await _command(component_ws, action="validate", config=config)

    paths = [error["path"] for error in got["errors"]]
    assert all(path[0] == "actions" for path in paths)
    assert {path[1] for path in paths} == {0, 1}
    assert ["actions", 1, "choose", 0, "sequence", 0] in [p[:6] for p in paths]


async def test_a_refused_config_imports_nothing_in_the_handler(
    component_ws: MockHAClientWebSocket,
) -> None:
    """The handler runs on the event loop, where Core reports an import as a
    blocking call and asks the user to file a bug against this integration."""
    with patch.object(
        importlib, "import_module", wraps=importlib.import_module
    ) as imported:
        got = await _command(component_ws, action="validate", config=_BAD_TRIGGER)

    assert got["status"] == "failed_triggers"
    looked_up = [call.args[0] for call in imported.call_args_list if call.args]
    assert "homeassistant.helpers.validation_errors" not in looked_up


async def test_validation_leaves_the_callers_config_unchanged(
    hass: HomeAssistant,
) -> None:
    """Core's backward-compat schema renames ``trigger`` to ``triggers`` in
    the dict it is given; the caller's own config must not change."""
    config = {
        "trigger": [{"trigger": "state", "entity_id": "light.porch"}],
        "actions": [],
    }
    sent = copy.deepcopy(config)
    await automation_config.async_automation_config(
        hass, {"action": "validate", "config": config}
    )
    assert config == sent


async def test_a_proposal_is_not_logged_as_a_broken_automation(
    component_ws: MockHAClientWebSocket, caplog: pytest.LogCaptureFixture
) -> None:
    """Checking a draft must not leave an error in the user's log saying an
    automation was disabled."""
    with caplog.at_level(logging.WARNING):
        await _command(component_ws, action="validate", config=_BAD_TRIGGER)
    assert not [
        r for r in caplog.records if r.name.startswith(automation_core.__name__)
    ]


async def test_config_core_cannot_even_name_is_a_schema_failure(
    component_ws: MockHAClientWebSocket,
) -> None:
    # Core's fallback id/alias/description check raises even when told not to.
    got = await _command(component_ws, action="validate", config={"alias": ["x"]})
    assert got["status"] == "failed_schema"
    assert "alias" in got["error"]


async def test_public_validator_stands_in_for_a_missing_private_one(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The public validator raises on every failure instead of reporting it.
    with pytest.raises((probatio.Invalid, HomeAssistantError)) as raised:
        await automation_core_config.async_validate_config_item(hass, "", {})
    error = raised.value
    # A Core build with only the public validator; this Core's public one
    # calls the private one, so it raises what it raised above.
    parts = automation_config.core_parts()
    parts.validate = None
    monkeypatch.setattr(automation_config, "core_parts", lambda: parts)
    public = AsyncMock(side_effect=error)
    parts.validate_or_raise = public

    got = await _command(component_ws, action="validate", config={})

    assert got == {"status": "failed_schema", "error": str(error)}
    public.assert_awaited_once()


async def test_core_without_a_validator_is_unavailable(
    component_ws: MockHAClientWebSocket,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    parts = automation_config.core_parts()
    parts.validate = None
    parts.validate_or_raise = None
    monkeypatch.setattr(automation_config, "core_parts", lambda: parts)
    got = await _command(component_ws, action="validate", config={})
    assert got["status"] == "unavailable"
    assert not _bridge_failed(caplog)


async def test_unexpected_core_failure_reaches_the_caller_as_a_command_error(
    component_ws: MockHAClientWebSocket, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failure Core cannot be made to raise here.
    parts = automation_config.core_parts()
    parts.validate = AsyncMock(side_effect=RuntimeError("blueprint store not loaded"))
    monkeypatch.setattr(automation_config, "core_parts", lambda: parts)
    reply = await ws_call(
        component_ws,
        "ha_mcp_tools/automation_config",
        action="validate",
        config={},
    )
    assert reply["success"] is False
    assert reply["error"]["message"] == "blueprint store not loaded"


# --- describe -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "core_descriptions"),
    [
        ("trigger", trigger.async_get_all_descriptions),
        ("condition", condition.async_get_all_descriptions),
    ],
)
async def test_descriptions_are_cores_own(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    kind: str,
    core_descriptions: Any,
) -> None:
    for domain in ("homeassistant", "light"):
        assert await async_setup_component(hass, domain, {})
    await hass.async_block_till_done()
    expected = await core_descriptions(hass)
    assert expected

    got = await _command(component_ws, action="describe", kind=kind)

    assert got == {"descriptions": expected}


async def test_core_without_descriptions_is_unavailable(
    component_ws: MockHAClientWebSocket,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delattr(condition, "async_get_all_descriptions")
    got = await _command(component_ws, action="describe", kind="condition")
    assert got["status"] == "unavailable"
    assert not _bridge_failed(caplog)


# --- lookup ---------------------------------------------------------------------


async def test_lookup_by_entity_id_returns_cores_registry_row(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """The list row lacked the aliases and capabilities the fallback's
    config/entity_registry/get row carries, so the field changed shape with
    the route."""
    await _load(hass, _MORNING)
    row = await ws_result(component_ws, "config/entity_registry/get", entity_id=MORNING)

    got = await _command(component_ws, action="lookup", entity_id=MORNING)

    assert got["found"] is True
    assert got["entity"] == row


async def test_lookup_by_config_id_finds_the_automation_not_another_platform(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
) -> None:
    entity_registry.async_get_or_create(
        "light", "hue", "1700", suggested_object_id="porch"
    )
    await _load(hass, _MORNING)
    got = await _command(component_ws, action="lookup", unique_id="1700")
    assert got["entity"]["entity_id"] == MORNING


@pytest.mark.parametrize("entity_id", ["automation.gone", "light.porch"])
async def test_lookup_without_an_automation_row_is_not_found(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
    entity_id: str,
) -> None:
    entity_registry.async_get_or_create(
        "light", "hue", "1700", suggested_object_id="porch"
    )
    await _load(hass, _MORNING)
    got = await _command(component_ws, action="lookup", entity_id=entity_id)
    assert got == {
        "found": False,
        "entity": None,
        "loaded": False,
        "validation": None,
        "references": None,
    }


async def test_lookup_reports_the_validation_issue_core_filed(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Core keeps an unavailable placeholder entity for a failed automation,
    whose reference readers answer empty sets; it was counted as loaded, so
    a failed blueprint automation read as one using no blueprint."""
    await _load(hass, _BAD_TRIGGER)
    issue = issue_registry.async_get_issue(
        "automation", f"{MORNING}_validation_failed_triggers"
    )
    assert issue is not None
    assert issue.translation_placeholders is not None

    got = await _command(component_ws, action="lookup", entity_id=MORNING)

    assert got["found"] is True
    assert got["validation"] == {
        "status": "failed_triggers",
        "error": issue.translation_placeholders["error"],
    }
    assert got["loaded"] is False
    assert got["references"] is None


async def test_issue_of_an_automation_whose_id_extends_this_one_is_ignored(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Read by id prefix, the other automation's issue was reported as this
    one's failure."""
    other = "automation.morning_validation_x"
    await _load(
        hass,
        _MORNING,
        {"id": "1701", "alias": "morning validation x"},
    )
    assert issue_registry.async_get_issue(
        "automation", f"{other}_validation_failed_schema"
    )

    got = await _command(component_ws, action="lookup", entity_id=MORNING)

    assert got["found"] is True
    assert got["validation"] is None


async def test_stored_issue_from_an_earlier_run_is_ignored(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    component_ws: MockHAClientWebSocket,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Core keeps a non-persistent issue across a restart only as an inactive
    record; reading it as current reported an automation fixed since then as
    still failing."""
    issue_id = f"{MORNING}_validation_failed_actions"
    # The record Core saved for the issue before the restart.
    hass_storage[ir.STORAGE_KEY] = {
        "version": ir.STORAGE_VERSION_MAJOR,
        "minor_version": ir.STORAGE_VERSION_MINOR,
        "data": {
            "issues": [
                {
                    "config_entry_id": None,
                    "config_subentry_id": None,
                    "created": "2026-01-01T00:00:00+00:00",
                    "dismissed_version": None,
                    "domain": "automation",
                    "is_persistent": False,
                    "issue_id": issue_id,
                }
            ]
        },
    }
    await ir.async_load(hass)
    await _load(hass, _MORNING)
    assert issue_registry.async_get_issue("automation", issue_id) is not None

    got = await _command(component_ws, action="lookup", entity_id=MORNING)

    assert got["loaded"] is True
    assert got["validation"] is None


async def test_lookup_carries_the_references_core_reads(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    await _load(hass, _MORNING)
    got = await _command(component_ws, action="lookup", entity_id=MORNING)
    assert got["loaded"] is True
    assert got["references"] == {
        "entities": ["light.hall", "light.porch"],
        "devices": ["d1"],
        "areas": [],
        "floors": ["f1"],
        "labels": ["l1", "l2"],
        "blueprint": _BLUEPRINT_PATH,
    }


async def test_templated_entity_targets_are_referenced_by_their_source(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """Core's reader keeps a templated item of an ``entity_id`` list as a
    Template, and sorting it with the ids failed; it is sent as its source."""
    templated: dict[str, Any] = {
        "id": "1701",
        "alias": "garden",
        "mode": "parallel",
        "triggers": [{"trigger": "event", "event_type": "garden_tap"}],
        "variables": {"tracking": "switch.tap", "unreliable": "switch.pump"},
        "actions": [
            {
                "action": "switch.turn_off",
                "target": {"entity_id": ["{{ tracking }}", "{{ unreliable }}"]},
            },
            {"action": "switch.turn_off", "target": {"entity_id": "{{ unreliable }}"}},
            {"action": "light.turn_on", "target": {"entity_id": "light.porch"}},
        ],
    }
    await _load(hass, templated)
    got = await _command(component_ws, action="lookup", entity_id="automation.garden")
    assert got["loaded"] is True
    assert got["references"]["entities"] == [
        "light.porch",
        "{{ tracking }}",
        "{{ unreliable }}",
    ]


async def test_references_are_absent_while_the_automation_is_not_loaded(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
) -> None:
    """The server could not tell a disabled automation from one that
    references nothing; ``loaded`` lets it say why."""
    await _load(hass, _MORNING)
    entity_registry.async_update_entity(
        MORNING, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert hass.states.get(MORNING) is None

    got = await _command(component_ws, action="lookup", entity_id=MORNING)

    assert got["found"] is True
    assert got["loaded"] is False
    assert got["references"] is None


async def test_lookup_answers_for_an_automation_written_without_an_id(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """An automation written without an ``id`` has no registry row. The lookup
    answered nothing for it, though Core holds its entity and reads what it
    references."""
    await _load(
        hass,
        {
            "alias": "no id",
            "triggers": [],
            "actions": [
                {"action": "light.turn_on", "target": {"entity_id": "light.porch"}}
            ],
        },
    )

    got = await _command(component_ws, action="lookup", entity_id="automation.no_id")

    assert (got["found"], got["entity"]) == (False, None)
    assert got["loaded"] is True
    assert got["validation"] is None
    assert got["references"]["entities"] == ["light.porch"]


async def test_a_blueprint_automation_that_failed_to_load_keeps_its_blueprint(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """Core still names the blueprint of an automation whose inputs made it
    fail; with all references dropped, the blueprint appeared nowhere."""
    inputs = {**_MORNING["use_blueprint"]["input"], "motion": "not an entity id"}
    await _load(
        hass,
        {**_MORNING, "use_blueprint": {"path": _BLUEPRINT_PATH, "input": inputs}},
    )

    got = await _command(component_ws, action="lookup", entity_id=MORNING)

    assert got["loaded"] is False
    assert got["validation"] is not None
    assert got["references"] == {"blueprint": _BLUEPRINT_PATH}


# --- lookup of a script -------------------------------------------------------

_SCRIPT_BLUEPRINT_PATH = "ha_mcp_test/flash.yaml"
_SCRIPT_BLUEPRINT = """\
blueprint:
  name: Flash
  domain: script
  input:
    target:
      selector: {target: {}}
sequence:
  - action: light.turn_on
    target: !input target
"""
FLASH = "script.flash"


async def _load_scripts(hass: HomeAssistant, scripts: dict[str, Any]) -> None:
    """Load ``scripts`` the way Core loads ``scripts.yaml`` at start."""
    await write_config_files(
        hass,
        {
            f"blueprints/script/{_SCRIPT_BLUEPRINT_PATH}": _SCRIPT_BLUEPRINT,
            "scripts.yaml": dump(scripts),
            "configuration.yaml": "script: !include scripts.yaml\n",
        },
    )
    await setup_from_configuration(hass, "script")


async def test_a_script_lookup_carries_the_references_core_reads(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    flash = {
        "use_blueprint": {
            "path": _SCRIPT_BLUEPRINT_PATH,
            "input": {"target": {"entity_id": ["light.porch"], "floor_id": "f1"}},
        }
    }
    await _load_scripts(hass, {"flash": flash})

    got = await _command(
        component_ws, action="lookup", domain="script", unique_id="flash"
    )

    assert got["found"] is True
    assert got["entity"]["entity_id"] == FLASH
    assert got["loaded"] is True
    assert got["validation"] is None
    assert got["references"] == {
        "entities": ["light.porch"],
        "devices": [],
        "areas": [],
        "floors": ["f1"],
        "labels": [],
        "blueprint": _SCRIPT_BLUEPRINT_PATH,
    }


async def test_a_script_lookup_reports_the_validation_issue_core_filed(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A blueprint script missing a required input fails to load; Core files
    a repair issue for it under the script domain and still names its
    blueprint."""
    await _load_scripts(
        hass, {"flash": {"use_blueprint": {"path": _SCRIPT_BLUEPRINT_PATH}}}
    )
    issue = issue_registry.async_get_issue(
        "script", f"{FLASH}_validation_failed_blueprint"
    )
    assert issue is not None
    assert issue.translation_placeholders is not None

    got = await _command(
        component_ws, action="lookup", domain="script", entity_id=FLASH
    )

    assert got["found"] is True
    assert got["validation"] == {
        "status": "failed_blueprint",
        "error": issue.translation_placeholders["error"],
    }
    assert got["loaded"] is False
    assert got["references"] == {"blueprint": _SCRIPT_BLUEPRINT_PATH}


async def test_a_script_lookup_does_not_answer_for_an_automation(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    await _load(hass, _MORNING)

    got = await _command(
        component_ws, action="lookup", domain="script", entity_id=MORNING
    )

    assert got["found"] is False


async def test_only_the_lookup_takes_the_script_domain(
    component_ws: MockHAClientWebSocket,
) -> None:
    """Answered, a script validate would run Core's automation validator."""
    reply = await ws_call(
        component_ws,
        "ha_mcp_tools/automation_config",
        action="validate",
        domain="script",
        config={},
    )
    assert not reply["success"]
    assert "validate is for automations" in reply["error"]["message"]


@pytest.mark.parametrize(
    "msg",
    [
        {"action": "validate"},
        {"action": "describe"},
        {"action": "lookup"},
        {"action": "lookup", "entity_id": ""},
    ],
    ids=[
        "validate-without-config",
        "describe-without-kind",
        "lookup-without-a-key",
        "lookup-empty-id",
    ],
)
async def test_request_without_its_input_is_refused_not_answered(
    component_ws: MockHAClientWebSocket, msg: dict[str, Any]
) -> None:
    """Answered, a validate without a config or a describe without a kind
    would read as Core's verdict on nothing, and a lookup without a key or of
    ``""`` as an automation that does not exist."""
    reply = await ws_call(component_ws, "ha_mcp_tools/automation_config", **msg)
    assert not reply["success"]
    assert f"{msg['action']} needs" in reply["error"]["message"]


async def test_references_are_the_readers_core_lists(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The kinds are Core's ``<kind>_in_automation`` readers in the module's
    ``__all__``, so a Core build from before floors were referenced answers
    the kinds it has."""
    await _load(hass, _MORNING)
    monkeypatch.delattr(automation_core, "floors_in_automation")
    monkeypatch.setattr(
        automation_core,
        "__all__",
        [name for name in automation_core.__all__ if name != "floors_in_automation"],
    )
    got = await _command(component_ws, action="lookup", entity_id=MORNING)
    assert got["references"] == {
        "entities": ["light.hall", "light.porch"],
        "devices": ["d1"],
        "areas": [],
        "labels": ["l1", "l2"],
        "blueprint": _BLUEPRINT_PATH,
    }
    assert not _bridge_failed(caplog)


async def test_core_without_a_reader_list_is_unavailable(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _load(hass, _MORNING)
    monkeypatch.delattr(automation_core, "__all__")
    got = await _command(component_ws, action="lookup", entity_id=MORNING)
    assert got["status"] == "unavailable"
    assert not _bridge_failed(caplog)


# --- registration ---------------------------------------------------------------


async def test_command_is_admin_gated(
    component_ws: MockHAClientWebSocket,
    component_ws_read_only: MockHAClientWebSocket,
) -> None:
    frame = {"action": "validate", "config": {"triggers": [], "actions": []}}
    refused = await ws_call(
        component_ws_read_only, "ha_mcp_tools/automation_config", **frame
    )
    assert refused["error"]["code"] == "unauthorized"
    answered = await ws_call(component_ws, "ha_mcp_tools/automation_config", **frame)
    assert answered["success"], answered
