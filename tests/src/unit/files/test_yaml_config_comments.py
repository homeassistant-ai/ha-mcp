"""ha_config_set_yaml leaves the comments around the edited key where they are.

ruamel keeps the comment lines above a key, and those that end the file, at the
end of the value before them, so an edit of that value used to move or delete
them. Each test compares the whole file the tool wrote on a real Core.
"""

from __future__ import annotations

from textwrap import indent
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_yaml_config import YamlConfigTools
from ha_mcp.tools.tools_yaml_read import YamlReadTools

from .._backup_core import backup_settings as backup_settings
from .._config_dir_yaml import write_config_files
from ._yaml_config_tool import _read
from ._yaml_config_tool import tool as tool

HEAD = "homeassistant:\n  name: Home\n\n"
COMMANDS = "shell_command:\n  one: echo 1\n"
NOTES = "\n# ===== Notifications =====\n\n# set up by hand\n"
NOTIFY = "notify: []\n"
INDENTED = "\n# Heating\n  # calibrated 2025-11\n" + NOTIFY
# What a user switched off is often left at the end of the file.
OLD = "\n# notify:\n#   - platform: group\n"


@pytest.mark.parametrize(
    "below",
    [NOTES + NOTIFY, INDENTED, OLD],
    ids=["next-key", "indented-line", "file-end"],
)
@pytest.mark.parametrize(
    ("edit", "written"),
    [
        pytest.param(
            {"action": "replace", "content": "one: echo 2\n"},
            "shell_command:\n  one: echo 2\n",
            id="replace",
        ),
        pytest.param(
            {"action": "add", "content": "two: echo 2\n"},
            COMMANDS + "  two: echo 2\n",
            id="add",
        ),
        pytest.param(
            {"action": "add", "content": "# new\ntwo: echo 2\n# last\nsix: echo 6\n"},
            COMMANDS + "# new\n  two: echo 2\n# last\n  six: echo 6\n",
            id="add-with-comments",
        ),
    ],
)
async def test_edit_keeps_the_comments_below_the_edited_key(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    edit: dict[str, Any],
    written: str,
    below: str,
) -> None:
    await write_config_files(hass, {"configuration.yaml": HEAD + COMMANDS + below})

    await tool.ha_config_set_yaml(yaml_path="shell_command", **edit)

    assert await _read(hass, "configuration.yaml") == HEAD + written + below


async def test_remove_of_the_last_key_keeps_the_comments_that_end_the_file(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    await write_config_files(hass, {"configuration.yaml": HEAD + COMMANDS + OLD})

    await tool.ha_config_set_yaml(yaml_path="shell_command", action="remove")

    assert await _read(hass, "configuration.yaml") == HEAD + OLD.lstrip("\n")


async def test_remove_keeps_the_comments_above_a_key_that_follows_a_flow_value(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """ruamel keeps those at the removed key, not at the value before it."""
    await write_config_files(
        hass, {"configuration.yaml": HEAD + NOTIFY + NOTES + COMMANDS + OLD}
    )

    await tool.ha_config_set_yaml(yaml_path="shell_command", action="remove")

    assert await _read(hass, "configuration.yaml") == HEAD + NOTIFY + NOTES + OLD


@pytest.mark.parametrize(
    "sibling",
    ["", "  resource_mode: yaml\n", "  <<: {resource_mode: yaml}\n"],
    ids=["alone", "sibling", "merged-sibling"],
)
async def test_remove_of_the_only_dashboard_keeps_the_comments_below_it(
    hass: HomeAssistant, tool: YamlConfigTools, sibling: str
) -> None:
    """``dashboards`` goes with its last entry, and ``lovelace`` if that is empty."""
    entry = (
        "    dash-one:\n      mode: yaml\n      title: One\n      filename: one.yaml\n"
    )
    below = (
        "    # dash-two:\n    #   mode: yaml\n\n  # resources: []\n" + NOTES + NOTIFY
    )
    lovelace = "lovelace:\n" + sibling
    await write_config_files(
        hass,
        {"configuration.yaml": HEAD + lovelace + "  dashboards:\n" + entry + below},
    )

    await tool.ha_config_set_yaml(
        yaml_path="lovelace.dashboards.dash-one", action="remove"
    )

    left = HEAD + (lovelace if sibling else "")
    assert await _read(hass, "configuration.yaml") == left + below


async def test_first_dashboard_is_added_to_an_empty_lovelace_key(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    below = NOTES + NOTIFY
    await write_config_files(
        hass, {"configuration.yaml": HEAD + "lovelace: {}\n" + below}
    )
    entry = "mode: yaml\ntitle: One\nfilename: dashboards/one.yaml\n"

    await tool.ha_config_set_yaml(
        yaml_path="lovelace.dashboards.dash-one", action="add", content=entry
    )

    written = "lovelace:\n  dashboards:\n    dash-one:\n" + indent(entry, " " * 6)
    assert await _read(hass, "configuration.yaml") == HEAD + written + below


@pytest.mark.parametrize(
    "last",
    [
        "  # inside\n- sensor:\n  - name: A\n    state: >\n      {{ 1 }}\n",
        "- sensor: []\n",
    ],
    ids=["block-scalar", "flow-collection"],
)
@pytest.mark.parametrize("below", [NOTES + NOTIFY, OLD], ids=["next-key", "file-end"])
async def test_add_to_a_list_keeps_the_comments_in_it_and_below_it(
    hass: HomeAssistant, tool: YamlConfigTools, last: str, below: str
) -> None:
    """ruamel keeps the comments behind a list elsewhere when its last value is
    a block scalar or a flow collection."""
    items = "template:\n  # first\n- !include sensors.yaml\n  # second\n" + last
    new = "- sensor:\n  - name: B\n    state: '2'\n"
    await write_config_files(
        hass,
        {"configuration.yaml": HEAD + items + below, "sensors.yaml": "sensor: []\n"},
    )

    await tool.ha_config_set_yaml(yaml_path="template", action="add", content=new)

    assert await _read(hass, "configuration.yaml") == HEAD + items + new + below


@pytest.mark.parametrize(
    ("before", "kept"),
    [("[]", ""), ("[{sensor: []}]", "- {sensor: []}\n")],
    ids=["empty", "one-line"],
)
async def test_add_to_a_list_on_one_line_writes_a_block_list(
    hass: HomeAssistant, tool: YamlConfigTools, before: str, kept: str
) -> None:
    """In a list on one line the template would be a quoted string."""
    new = (
        "# new\n- sensor:\n  - name: B\n    state: >\n      {{ 1 }}\n"
        "# last\n- sensor: []\n"
    )
    below = NOTES + NOTIFY
    await write_config_files(
        hass, {"configuration.yaml": HEAD + f"template: {before}\n" + below}
    )

    await tool.ha_config_set_yaml(yaml_path="template", action="add", content=new)

    written = "template:\n" + kept + new
    assert await _read(hass, "configuration.yaml") == HEAD + written + below


async def test_add_over_a_nested_key_keeps_the_comments_below_that_key(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    groups = "group:\n  one:\n    name: One\n\n  # upstairs\n  two:\n    name: Two\n"
    await write_config_files(hass, {"configuration.yaml": HEAD + groups})

    await tool.ha_config_set_yaml(
        yaml_path="group", action="add", content="one:\n  name: New\n"
    )

    edited = groups.replace("name: One", "name: New")
    assert await _read(hass, "configuration.yaml") == HEAD + edited


@pytest.mark.parametrize(
    ("key", "before", "new"),
    [
        pytest.param(
            "utility_meter",
            "group:\n  one:\n    name: &name One\n"
            + NOTES
            + "utility_meter:\n  daily:\n    source: sensor.a\n    name: *name\n",
            "six:\n  source: sensor.b\n",
            id="alias",
        ),
        pytest.param(
            "group",
            "group:\n  one: &one\n    name: One\n    all: true\n"
            "  two:\n    <<: *one\n    name: Two\n",
            "six:\n  name: Six\n",
            id="merge-key",
        ),
    ],
)
async def test_add_below_an_alias_or_a_merge_key_moves_no_comment(
    hass: HomeAssistant, tool: YamlConfigTools, key: str, before: str, new: str
) -> None:
    """ruamel gives an alias the comment below its anchor, and lists merged keys
    after a mapping's own."""
    await write_config_files(hass, {"configuration.yaml": HEAD + before + OLD})

    await tool.ha_config_set_yaml(yaml_path=key, action="add", content=new)

    written = HEAD + before + indent(new, "  ") + OLD
    assert await _read(hass, "configuration.yaml") == written


@pytest.mark.parametrize(
    ("edit", "saved", "written"),
    [
        pytest.param(
            {"action": "replace", "content": "- binary_sensor: []\n"},
            "- sensor: []\n",
            "template:\n- binary_sensor: []\n",
            id="replace",
        ),
        pytest.param(
            {"action": "add", "content": "- binary_sensor: []\n"},
            "- &id001\n  sensor: []\n",
            "template:\n- *id001\n- binary_sensor: []\n",
            id="add",
        ),
        pytest.param({"action": "remove"}, "- sensor: []\n", "", id="remove"),
    ],
)
async def test_edit_of_an_alias_keeps_the_comment_below_its_anchor(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    edit: dict[str, Any],
    saved: str,
    written: str,
) -> None:
    key, comment, below = "template saved:", "# keep with saved\n", NOTES + NOTIFY
    anchor = f"{key} &items\n- sensor: []\n{comment}"
    await write_config_files(
        hass, {"configuration.yaml": f"{HEAD}{anchor}template: *items\n{below}"}
    )

    await tool.ha_config_set_yaml(yaml_path="template", **edit)

    edited = f"{HEAD}{key}\n{saved}{comment}{written}{below}"
    assert await _read(hass, "configuration.yaml") == edited


@pytest.mark.parametrize("indent", ["", "  "])
async def test_an_added_item_may_end_with_the_text_of_the_next_heading(
    hass: HomeAssistant, tool: YamlConfigTools, indent: str
) -> None:
    items = "template:\n- sensor: []\n"
    new = f"- sensor:\n  - name: B\n    state: '2'\n{indent}# Notifications\n"
    below = "# Notifications\n" + NOTIFY
    await write_config_files(hass, {"configuration.yaml": HEAD + items + below})

    await tool.ha_config_set_yaml(yaml_path="template", action="add", content=new)

    assert await _read(hass, "configuration.yaml") == HEAD + items + new + below


async def test_text_read_from_the_file_does_not_double_the_comments(
    hass: HomeAssistant, tool: YamlConfigTools, core_client: HomeAssistantClient
) -> None:
    """ha_config_get_yaml returns a key with the comments below it; written
    back with one value changed, they are in the file once."""
    below = NOTES + NOTIFY
    await write_config_files(hass, {"configuration.yaml": HEAD + COMMANDS + below})
    read = await YamlReadTools(core_client).ha_config_get_yaml(
        yaml_path="shell_command", include_content=True
    )

    await tool.ha_config_set_yaml(
        yaml_path="shell_command",
        action="replace",
        content=read["matches"][0]["content"].replace("echo 1", "echo 2"),
    )

    edited = COMMANDS.replace("echo 1", "echo 2")
    assert await _read(hass, "configuration.yaml") == HEAD + edited + below


@pytest.mark.parametrize("dashboard", ["dash-one", "dash-two"])
async def test_dashboard_replace_keeps_the_comments_at_every_level(
    hass: HomeAssistant, tool: YamlConfigTools, dashboard: str
) -> None:
    """The last dashboard ends the whole ``lovelace`` value, so the comments
    above the next top-level key are at its end."""
    entry = "      mode: yaml\n      title: {}\n      filename: dashboards/{}.yaml\n"
    before = (
        HEAD
        + "lovelace:\n  dashboards:\n    dash-one:\n"
        + entry.format("Old", "dash-one")
        + "\n    # the second one\n    dash-two:\n"
        + entry.format("Old", "dash-two")
        + NOTES
        + NOTIFY
    )
    await write_config_files(hass, {"configuration.yaml": before})

    await tool.ha_config_set_yaml(
        yaml_path=f"lovelace.dashboards.{dashboard}",
        action="replace",
        content=f"mode: yaml\ntitle: New\nfilename: dashboards/{dashboard}.yaml\n",
    )

    assert await _read(hass, "configuration.yaml") == before.replace(
        entry.format("Old", dashboard), entry.format("New", dashboard)
    )
