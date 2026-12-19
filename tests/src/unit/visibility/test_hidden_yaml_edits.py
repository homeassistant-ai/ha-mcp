"""Enforce mode keeps ha_config_set_yaml off a file that defines a hidden item.

Both answers of the tool carry the file's text: the preview's diff and the
applied write's diff show the lines around the edited key, and the write's
pre-write snapshot keeps the whole file. While enforce mode hides a script,
scene or automation that a YAML file defines, an edit of that file is refused
before the component is asked and before a snapshot is taken.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from ha_mcp import backup_manager as bm
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import Settings
from ha_mcp.tools.tools_yaml_config import YamlConfigTools
from ha_mcp.visibility.model import VisibilityConfig

from .._backup_core import backup_settings as backup_settings
from .._backup_core import manage_backup
from .._config_dir_yaml import write_config_files
from .._core_setup import set_up_tools_entry
from .._tool_errors import error_body
from ._visibility_core import enforce_hiding, error_code

HIDDEN = "script.secret_door"
CONFIGURATION = "script:\n  secret_door:\n    sequence: []\n"
SHELL_COMMAND = "ring: echo ring\n"


async def _read(hass: HomeAssistant, file: str = "configuration.yaml") -> str:
    return await hass.async_add_executor_job(Path(hass.config.path(file)).read_text)


@pytest.fixture
async def manager(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    backup_settings: Settings,
) -> bm.BackupManager:
    """The backup manager on a ``hass`` whose configuration.yaml defines the
    script, with the File & YAML Tools entry set up."""
    assert await async_setup_component(hass, "config", {})
    await set_up_tools_entry(hass)
    await write_config_files(hass, {"configuration.yaml": CONFIGURATION})
    return bm.get_backup_manager(component_core_client, backup_settings)


@pytest.mark.parametrize("confirm", [True, False], ids=["preview", "write"])
async def test_an_edit_of_a_file_defining_a_hidden_item_is_refused(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    confirm: bool,
) -> None:
    """The preview's diff, the write's diff and its snapshot would each show
    the hidden script's definition."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", confirm)
    enforce_hiding(set_config, HIDDEN)

    with pytest.raises(ToolError) as excinfo:
        await YamlConfigTools(component_core_client).ha_config_set_yaml(
            yaml_path="shell_command", action="add", content=SHELL_COMMAND
        )

    assert error_code(excinfo) == "ENTITY_VISIBILITY_ENFORCED"
    assert await _read(hass) == CONFIGURATION
    assert [s for s in manager.list_snapshots() if s["domain"] == "yaml"] == []


@pytest.mark.parametrize("confirm", [True, False], ids=["preview", "write"])
async def test_an_edit_of_a_package_file_defining_a_hidden_item_is_refused(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    confirm: bool,
) -> None:
    """The check reads the file the edit targets, not configuration.yaml."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": "homeassistant:\n"
            "  packages: !include_dir_named packages\n",
            "packages/doors.yaml": CONFIGURATION,
        },
    )
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", confirm)
    enforce_hiding(set_config, HIDDEN)

    with pytest.raises(ToolError) as excinfo:
        await YamlConfigTools(component_core_client).ha_config_set_yaml(
            file="packages/doors.yaml",
            yaml_path="shell_command",
            action="add",
            content=SHELL_COMMAND,
        )

    assert error_code(excinfo) == "ENTITY_VISIBILITY_ENFORCED"
    assert await _read(hass, "packages/doors.yaml") == CONFIGURATION
    assert [s for s in manager.list_snapshots() if s["domain"] == "yaml"] == []


@pytest.mark.parametrize("confirm", [True, False], ids=["preview", "write"])
async def test_an_edit_while_the_configuration_does_not_load_is_refused(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    confirm: bool,
) -> None:
    """No edit counts as a repair: nothing tells which file defines the hidden
    item, and both answers show the file's lines. The way out offered is one
    that reaches the file: ha_write_file by default refuses configuration.yaml."""
    broken = CONFIGURATION + "shell_command: !include missing.yaml\n"
    await write_config_files(hass, {"configuration.yaml": broken})
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", confirm)
    enforce_hiding(set_config, HIDDEN)

    with pytest.raises(ToolError) as excinfo:
        await YamlConfigTools(component_core_client).ha_config_set_yaml(
            yaml_path="input_boolean", action="add", content="door_open: {}\n"
        )

    assert error_code(excinfo) == "CONFIG_INVALID"
    suggestions = " ".join(error_body(excinfo)["error"]["suggestions"])
    assert 'ha_manage_backup(scope="edits") restore' in suggestions
    assert "ha_write_file" not in suggestions
    assert await _read(hass) == broken


async def test_an_edit_of_a_file_defining_nothing_hidden_still_runs(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check refuses only a file that holds a hidden definition."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, "script.other_door")

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="shell_command", action="add", content=SHELL_COMMAND
    )

    assert result["success"] is True
    assert "shell_command" in await _read(hass)


BROKEN = "    sequence:\n      - delay: soon\n"
PACKAGES = "homeassistant:\n  packages: !include_dir_named packages\n"
HIDDEN_BROKEN = {"packages/doors.yaml": "script:\n  secret_door:\n" + BROKEN}
FINE = "  other_door:\n    sequence: []\n"


@pytest.mark.parametrize(
    ("core", "scripts", "reported", "check"),
    [
        pytest.param(
            "",
            "script:\n  other_door:\n" + BROKEN,
            ["other_door"],
            "warnings",
            id="kept",
        ),
        pytest.param("", "script:\n" + FINE, [], "ok", id="only hidden"),
        pytest.param(
            "",
            "script:\n" + FINE + "rest_command:\n  ring: 5\n",
            [],
            "warnings",
            id="only hidden, with a warning",
        ),
        # An invalid core section stops the packages from merging, so here the
        # hidden script comes from scripts.yaml.
        pytest.param(
            "  unit_system: bogus\n",
            "script: !include scripts.yaml\n",
            [],
            "errors",
            id="only hidden, with an error",
        ),
    ],
)
async def test_the_post_write_check_leaves_out_a_hidden_item(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    core: str,
    scripts: str,
    reported: list[str],
    check: str,
) -> None:
    """An edit of another file reports the items Core does not load by key,
    which the outbound scan does not match: the hidden one is left out."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES + core + scripts,
            "scripts.yaml": "secret_door:\n  sequence:\n    - delay: soon\n",
            **HIDDEN_BROKEN,
        },
    )
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN)

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="shell_command", action="add", content=SHELL_COMMAND
    )

    assert result["written"] is True
    assert result["config_check"] == check, result
    invalid = result.get("config_check_invalid_items", [])
    assert [item["id"] for item in invalid] == reported


# What the reload reports: (logger, message) and (issue_id, issue_domain,
# placeholder), each with whether it stays beside the hidden script.
RELOAD_LOG = [
    ("probe.key", "Script 'Secret_Door' broke", False),
    ("homeassistant.components.script", "Script with alias 'Gate' broke", False),
    ("probe.name", "Hidden Gate Opener broke", False),
    ("probe.longer", "Script 'secret_doorbell' broke", True),
    ("probe.prefixed", "Script 'old_secret_door' broke", True),
    ("probe.other", "Script 'front_door' broke", True),
]
REPAIRS = [
    ("names_it", "time_date", "time_date", "secret_door", False),
    ("raised_for_scripts", "time_date", "script", "anything", False),
    ("script_owns_it", "script", "time_date", "anything", False),
    ("other", "time_date", "time_date", "front_door", True),
]


async def test_the_reload_report_leaves_out_what_names_a_hidden_item(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core's log and repairs name a script by its key or by its alias, which
    the outbound scan does not match: an entry that may name the hidden one is
    left out, and so is one with its friendly name, which the scan would
    answer by refusing the applied write."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES,
            "packages/doors.yaml": "script:\n  secret_door:\n    sequence: []\n",
        },
    )
    hass.states.async_set(HIDDEN, "off", {"friendly_name": "Hidden Gate Opener"})
    for domain in ("system_log", "sensor", "repairs"):
        assert await async_setup_component(hass, domain, {})
    for issue_id, domain, issue_domain, name, _ in REPAIRS:
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            issue_domain=issue_domain,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=issue_id,
            translation_placeholders={"name": name},
        )

    async def _reload(call: object) -> None:
        for logger, message, _ in RELOAD_LOG:
            logging.getLogger(logger).error(message)
        try:
            raise RuntimeError("Script 'secret_door' broke")
        except RuntimeError:  # named only in the entry's exception text
            logging.getLogger("probe.exception").exception("A reload failed")

    hass.services.async_register("time_date", "reload", _reload)
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN)

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="sensor", action="add", content="- platform: time_date\n"
    )

    assert result["reload_service"] == "time_date.reload"
    assert "config_check_invalid_items" not in result
    assert [i["issue_id"] for i in result["repair_issues"]] == [
        issue for issue, *_, kept in REPAIRS if kept
    ]
    assert {e["name"] for e in result["reload_log"]} == {
        logger for logger, _, kept in RELOAD_LOG if kept
    }


async def test_a_restore_leaves_out_a_hidden_item(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore of a YAML backup answers with the same check."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES + "shell_command:\n  " + SHELL_COMMAND,
            **HIDDEN_BROKEN,
        },
    )
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN)
    await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="shell_command", action="replace", content="knock: echo knock\n"
    )
    [taken] = [s for s in manager.list_snapshots() if s["domain"] == "yaml"]

    result = await manage_backup(
        component_core_client,
        scope="edits",
        action="restore",
        backup_name=taken["name"],
    )

    restored = result["data"]["result"]
    assert restored["config_check"] == "ok", restored
    assert "config_check_invalid_items" not in restored


HIDDEN_AUTOMATION = "automation.secret_alarm"
ALARM = (
    "  - id: alarm_rule\n    alias: Secret alarm\n    triggers: []\n    actions: []\n"
)
BROKEN_ALARM = (
    "  - id: alarm_rule\n    alias: Secret alarm\n"
    "    triggers:\n      - trigger: state\n    actions: []\n"
)


def _register_alarm(hass: HomeAssistant, config_id: str = "alarm_rule") -> None:
    """The registry row that names the YAML automation ``config_id``: hiding
    its entity_id hides that config id."""
    er.async_get(hass).async_get_or_create(
        "automation", "automation", config_id, suggested_object_id="secret_alarm"
    )


async def test_an_edit_of_a_file_defining_a_hidden_automation_is_refused(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An automation is found by its config id, not by a script's key."""
    defined = "automation:\n" + ALARM
    await write_config_files(hass, {"configuration.yaml": defined})
    _register_alarm(hass)
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN_AUTOMATION)

    with pytest.raises(ToolError) as excinfo:
        await YamlConfigTools(component_core_client).ha_config_set_yaml(
            yaml_path="shell_command", action="add", content=SHELL_COMMAND
        )

    assert error_code(excinfo) == "ENTITY_VISIBILITY_ENFORCED"
    assert await _read(hass) == defined


async def test_the_post_write_check_leaves_out_a_hidden_automation(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core reports the broken automation by its config id, which the outbound
    scan does not match."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES,
            "packages/alarm.yaml": "automation:\n" + BROKEN_ALARM,
        },
    )
    _register_alarm(hass)
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN_AUTOMATION)

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="shell_command", action="add", content=SHELL_COMMAND
    )

    assert result["written"] is True
    assert result["config_check"] == "ok", result
    assert "config_check_invalid_items" not in result


async def test_a_hidden_automation_without_an_id_is_not_found(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The documented exception: with no config id to match, the file that
    defines the automation is edited and the check reports the automation,
    even though the hidden automation's config id is the string ``None``."""
    without_id = "  - alias: Secret alarm\n    triggers:\n      - trigger: state\n"
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES,
            "packages/alarm.yaml": "automation:\n" + without_id + "    actions: []\n",
        },
    )
    _register_alarm(hass, "None")
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN_AUTOMATION)

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        file="packages/alarm.yaml",
        yaml_path="shell_command",
        action="add",
        content=SHELL_COMMAND,
    )

    assert result["written"] is True
    [reported] = result["config_check_invalid_items"]
    assert (reported["domain"], reported["id"]) == ("automation", None)


@pytest.mark.parametrize(
    ("hidden", "alarm_id", "log"),
    [
        pytest.param(
            HIDDEN_AUTOMATION,
            "alarm_rule",
            [
                ("homeassistant.components.automation", "'Secret alarm' failed", False),
                ("probe.id", "Rule 'ALARM_RULE' broke", False),
                ("probe.other", "Rule 'front_door' broke", True),
            ],
            id="automation",
        ),
        pytest.param(
            HIDDEN_AUTOMATION,
            "alarm(rule",
            [
                ("probe.id", "Rule 'alarm(rule' broke", False),
                ("probe.other", "Rule 'alarm_rule' broke", True),
            ],
            id="config id with a regex character",
        ),
        pytest.param(
            HIDDEN_AUTOMATION,
            "error",
            [
                ("probe.id", "Rule 'error' broke", False),
                ("probe.other", "Rule 'front_door' broke", True),
            ],
            id="config id that is also the entries' log level",
        ),
        pytest.param(
            "light.secret_lamp",
            "alarm_rule",
            [
                ("homeassistant.components.script", "Script 'x' broke", True),
                ("probe.any", "Rule 'alarm_rule' broke", True),
            ],
            id="no script, scene or automation",
        ),
    ],
)
async def test_the_reload_report_leaves_out_only_what_names_the_hidden_item(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    hidden: str,
    alarm_id: str,
    log: list[tuple[str, str, bool]],
) -> None:
    """A hidden automation's domain and config id are left out, whatever the
    case; while nothing with a key is hidden, every entry stays."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES,
            "packages/alarm.yaml": "automation:\n"
            + ALARM.replace("alarm_rule", alarm_id),
        },
    )
    er.async_get(hass).async_get_or_create(
        "automation", "automation", alarm_id, suggested_object_id="secret_alarm"
    )
    for domain in ("system_log", "sensor"):
        assert await async_setup_component(hass, domain, {})

    async def _reload(call: object) -> None:
        for logger, message, _ in log:
            logging.getLogger(logger).error(message)

    hass.services.async_register("time_date", "reload", _reload)
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, hidden)

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="sensor", action="add", content="- platform: time_date\n"
    )

    assert {e["name"] for e in result["reload_log"]} == {
        logger for logger, _, kept in log if kept
    }


@pytest.mark.parametrize(
    ("alarm_id", "placeholder", "kept"),
    [
        pytest.param("YEAR", "front_door", True, id="config id is the year"),
        pytest.param("error", "error", False, id="placeholder is the config id"),
        pytest.param("error", "front_door", True, id="config id is a severity"),
    ],
)
async def test_a_repair_is_left_out_only_where_it_names_the_hidden_item(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    alarm_id: str,
    placeholder: str,
    kept: bool,
) -> None:
    """A repair's own date and severity name nothing; its placeholders do."""
    alarm_id = alarm_id.replace("YEAR", str(dt_util.utcnow().year))
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES,
            "packages/alarm.yaml": "automation:\n"
            + ALARM.replace("alarm_rule", alarm_id),
        },
    )
    er.async_get(hass).async_get_or_create(
        "automation", "automation", alarm_id, suggested_object_id="secret_alarm"
    )
    for domain in ("system_log", "sensor", "repairs"):
        assert await async_setup_component(hass, domain, {})
    ir.async_create_issue(
        hass,
        "time_date",
        "probe",
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="probe",
        translation_placeholders={"name": placeholder},
    )
    hass.services.async_register("time_date", "reload", lambda call: None)
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN_AUTOMATION)

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="sensor", action="add", content="- platform: time_date\n"
    )

    assert [i["issue_id"] for i in result["repair_issues"]] == (
        ["probe"] if kept else []
    )
