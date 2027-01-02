"""ha_config_set_yaml on package files: the ones Home Assistant loads."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from homeassistant.core import HomeAssistant

from ha_mcp import config
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.tools.tools_yaml_config import YamlConfigTools

from .._backup_core import backup_settings as backup_settings
from .._config_dir_yaml import write_config_files
from .._tool_errors import error_body
from ._yaml_config_tool import CONFIGURATION, PACKAGES, _exists, _loaded, _read
from ._yaml_config_tool import tool as tool

SCRIPT = "lights:\n  sequence: []\n"
INCLUDED = "homeassistant:\n  packages:\n    lights: !include packages/lights.yaml\n"
CUSTOMIZE = "homeassistant:\n  customize: {}\n"


DOORS = "homeassistant:\n  packages:\n    doors: !include packages/doors.yaml\n"


@pytest.mark.parametrize(
    ("configuration", "doors", "lights", "named"),
    [
        pytest.param(CONFIGURATION, CUSTOMIZE, "", "none found", id="no packages"),
        pytest.param(
            "homeassistant:\n  packages: !include_dir_named rooms\n",
            CUSTOMIZE,
            "",
            "rooms/*.yaml",
            id="another folder",
        ),
        pytest.param(DOORS, CUSTOMIZE, "", "none found", id="another included file"),
        pytest.param(
            "homeassistant:\n  packages:\n    placeholder:\n",
            CUSTOMIZE,
            "",
            "none found",
            id="empty package written inline",
        ),
        pytest.param(
            DOORS, "", CUSTOMIZE, "none found", id="filled file, empty one included"
        ),
        pytest.param(
            "homeassistant:\n  packages:\n    placeholder: {}\n",
            CUSTOMIZE,
            None,
            "none found",
            id="new file, empty package written inline",
        ),
    ],
)
async def test_a_package_file_home_assistant_does_not_load_is_refused(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    configuration: str,
    doors: str,
    lights: str | None,
    named: str,
) -> None:
    """Written there, the script would never load, whatever the reply said."""
    files = {"configuration.yaml": configuration, "packages/doors.yaml": doors}
    if lights is not None:
        files["packages/lights.yaml"] = lights
    await write_config_files(hass, files)

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            file="packages/lights.yaml",
            yaml_path="script",
            action="add",
            content=SCRIPT,
        )

    assert named in str(refused.value)
    if lights is None:
        assert not await _exists(hass, "packages/lights.yaml")
    else:
        assert await _read(hass, "packages/lights.yaml") == lights


async def test_a_refusal_by_the_component_carries_an_error_code(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """The component refuses the file; the agent gets the code and the call."""
    await write_config_files(
        hass, {"configuration.yaml": "homeassistant:\n  packages: {}\n"}
    )

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            file="packages/lights.yaml",
            yaml_path="script",
            action="add",
            content=SCRIPT,
        )

    body = error_body(refused)
    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "packages/lights.yaml" in body["error"]["message"]
    assert (body["file"], body["yaml_path"], body["action"]) == (
        "packages/lights.yaml",
        "script",
        "add",
    )


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize(
    ("file", "file_tools", "named"),
    [
        pytest.param("template.yaml", True, "ha_write_file", id="file tools on"),
        pytest.param(
            "template.yaml", False, "ask the user to edit it", id="file tools off"
        ),
        pytest.param("packages/a.yaml", True, "include this file", id="unloaded"),
        pytest.param("./packages/a.yaml", True, "include this file", id="dot path"),
        pytest.param(".storage/a.yaml", True, "No file tool", id="never allowed"),
        pytest.param("/config/a.yaml", True, "traversal", id="absolute path"),
    ],
)
async def test_a_refused_file_comes_with_a_step_that_can_work(
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
    preview: bool,
    file: str,
    file_tools: bool,
    named: str,
) -> None:
    """The refusal of a file this tool never edits names a step that fits the
    file and the enabled tools, also when the pre-write backup could not read it."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", preview)
    monkeypatch.setattr(backup_settings, "enable_filesystem_tools", file_tools)

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(file=file, yaml_path="template", action="remove")

    error = error_body(refused)["error"]
    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    assert named in str(error)


@pytest.mark.parametrize(
    ("failure", "named"),
    [
        pytest.param(
            OSError(28, "No space left on device"), "No space left", id="disk full"
        ),
        pytest.param(PermissionError(13, "denied"), "Permission denied", id="denied"),
    ],
)
async def test_a_write_that_fails_is_no_refusal(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    monkeypatch: pytest.MonkeyPatch,
    failure: OSError,
    named: str,
) -> None:
    """A file Home Assistant cannot write is not the request's fault."""
    await write_config_files(hass, {"configuration.yaml": ""})

    def _fail(*_args: Any) -> None:
        raise failure

    monkeypatch.setattr("custom_components.ha_mcp_tools.write_keeping_newlines", _fail)
    with pytest.raises(ToolError) as failed:
        await tool.ha_config_set_yaml(
            yaml_path="shell_command", action="add", content="ring: echo ring\n"
        )

    error = error_body(failed)["error"]
    assert error["code"] == "SERVICE_CALL_FAILED"
    assert named in error["message"]


@pytest.mark.parametrize(
    ("held", "named"),
    [
        pytest.param("lights: [\n", "Cannot parse existing file", id="broken YAML"),
        pytest.param("- lights\n", "root is not a YAML mapping", id="a list"),
    ],
)
async def test_a_file_whose_yaml_is_not_a_mapping_is_no_refusal(
    hass: HomeAssistant, tool: YamlConfigTools, held: str, named: str
) -> None:
    """The request is fine; the file it targets must be repaired first."""
    await write_config_files(
        hass, {"configuration.yaml": PACKAGES, "packages/lights.yaml": held}
    )

    with pytest.raises(ToolError) as failed:
        await tool.ha_config_set_yaml(
            file="packages/lights.yaml",
            yaml_path="script",
            action="add",
            content=SCRIPT,
        )

    body = error_body(failed)
    assert body["error"]["code"] == "CONFIG_INVALID"
    assert named in body["error"]["message"]
    assert body["component_error_code"] == "file_invalid"
    assert await _read(hass, "packages/lights.yaml") == held


@pytest.mark.parametrize(
    ("file", "named"),
    [
        pytest.param("packages/.lights.yaml", "skips '.lights.yaml'", id="dot file"),
        pytest.param("packages/.old/lights.yaml", "skips '.old'", id="dot folder"),
        pytest.param("packages/_lights.yaml", "invalid slug", id="leading underscore"),
        pytest.param("packages/Lights.yaml", "invalid slug", id="capital letter"),
    ],
)
async def test_a_file_in_a_bound_folder_home_assistant_skips_is_refused(
    hass: HomeAssistant, tool: YamlConfigTools, file: str, named: str
) -> None:
    """Core's loader would never read it, so nothing written there loads."""
    await write_config_files(hass, {"configuration.yaml": PACKAGES})

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            file=file, yaml_path="shell_command", action="add", content="ring: echo\n"
        )

    assert "would not be loaded" in str(refused.value)
    assert named in str(refused.value)
    assert not await _exists(hass, file)


async def test_a_file_name_is_no_package_name_in_a_merged_folder(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """``!include_dir_merge_named`` takes the package names from the keys."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": (
                "homeassistant:\n  packages: !include_dir_merge_named packages\n"
            )
        },
    )

    result = await tool.ha_config_set_yaml(
        file="packages/_lights.yaml",
        yaml_path="shell_command",
        action="add",
        content="ring: echo\n",
    )

    assert result["written"] is True


async def test_a_package_file_holding_a_tag_is_written(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """PyYAML cannot read a Home Assistant tag such as !secret: the file still
    counts as loaded by its keys."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": "homeassistant:\n  packages:\n"
            "    placeholder: {}\n    lights: !include packages/lights.yaml\n",
            "packages/lights.yaml": "shell_command:\n  ring: !secret ring\n",
            "secrets.yaml": "ring: echo ring\n",
        },
    )

    result = await tool.ha_config_set_yaml(
        file="packages/lights.yaml", yaml_path="script", action="add", content=SCRIPT
    )

    assert result["written"] is True
    written = await _read(hass, "packages/lights.yaml")
    assert "!secret ring" in written
    assert "script:" in written


async def test_a_file_a_package_includes_deeper_is_refused(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file holds a package's customize section, not a package: a top-level
    key written there is not read, but what the file defines can be edited."""
    monkeypatch.setattr(backup_settings, "enable_filesystem_tools", True)
    customize = "light.desk:\n  icon: mdi:lamp\n"
    await write_config_files(
        hass,
        {
            "configuration.yaml": "homeassistant:\n  packages:\n    lights:\n"
            "      homeassistant:\n        customize: !include packages/lights.yaml\n",
            "packages/lights.yaml": customize,
        },
    )

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            file="packages/lights.yaml",
            yaml_path="script",
            action="add",
            content=SCRIPT,
        )

    error = error_body(refused)["error"]
    assert "File 'packages/lights.yaml' is not allowed" in error["message"]
    assert "use ha_write_file with edits" in str(error)
    assert await _read(hass, "packages/lights.yaml") == customize


@pytest.mark.parametrize(
    ("configuration", "package"),
    [
        pytest.param(
            PACKAGES,
            CUSTOMIZE,
            id="bound folder",
        ),
        pytest.param(INCLUDED, CUSTOMIZE, id="included file"),
        pytest.param(INCLUDED, "# to fill\n", id="empty included file"),
        pytest.param(INCLUDED, "{}\n", id="included file left with no keys"),
        pytest.param(
            INCLUDED + "broken: [\n",
            CUSTOMIZE,
            id="configuration that does not load",
        ),
    ],
)
async def test_a_package_file_home_assistant_loads_is_written(
    hass: HomeAssistant, tool: YamlConfigTools, configuration: str, package: str
) -> None:
    """A bound folder and a file a package includes are loaded, an empty one
    too. A configuration that does not load cannot tell, so the write runs as
    before and can repair the file."""
    await write_config_files(
        hass, {"configuration.yaml": configuration, "packages/lights.yaml": package}
    )

    result = await tool.ha_config_set_yaml(
        file="packages/lights.yaml", yaml_path="script", action="add", content=SCRIPT
    )

    assert result["written"] is True
    assert (await _loaded(hass, "packages/lights.yaml"))["script"] == yaml.safe_load(
        SCRIPT
    )


async def test_a_labelled_key_names_the_helper_of_its_domain(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """Core reads ``utility_meter 2`` as ``utility_meter``, which has a helper."""
    result = await tool.ha_config_set_yaml(
        yaml_path="utility_meter 2",
        action="add",
        content="power:\n  source: sensor.power\n",
    )

    assert result["helper_equivalent"] == "utility_meter"
