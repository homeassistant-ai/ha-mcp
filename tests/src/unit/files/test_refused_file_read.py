"""A path the component refuses to read is reported with what the user can do.

An agent usually reads a file before it edits it, so the read refusal itself
has to say whether the path can be added under Custom filesystem paths.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools.const import ALLOWED_VOLUME_ROOTS
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_filesystem import FilesystemTools
from ha_mcp.tools.tools_yaml_read import YamlReadTools

from .._file_services import make_file_service
from .._tool_errors import error_body

Read = Callable[[HomeAssistantClient, str], Awaitable[Any]]

each_read_tool = pytest.mark.parametrize(
    "read",
    [
        lambda client, path: FilesystemTools(client).ha_read_file(path=path),
        lambda client, path: YamlReadTools(client).ha_config_get_yaml(
            yaml_path="template", file=path
        ),
    ],
    ids=["ha_read_file", "ha_config_get_yaml"],
)


@each_read_tool
@pytest.mark.parametrize(
    ("path", "suggestion"),
    [
        ("template.yaml", "under Custom filesystem paths in the ha-mcp settings UI"),
        (
            "/config/configuration.yaml",
            f"only under {', '.join(ALLOWED_VOLUME_ROOTS)}; name a file",
        ),
    ],
)
async def test_the_refusal_says_whether_the_settings_can_allow_the_path(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    read: Read,
    path: str,
    suggestion: str,
) -> None:
    await make_file_service(hass)

    with pytest.raises(ToolError) as exc:
        await read(component_core_client, path)

    body = error_body(exc)
    assert body["error"]["message"] == f"Path not allowed: {path}"
    assert suggestion in body["error"]["suggestion"]
    assert "Allowed paths: configuration.yaml" in body["component_error"]


@each_read_tool
async def test_another_read_failure_is_raised_as_the_component_sent_it(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, read: Read
) -> None:
    await make_file_service(hass)

    with pytest.raises(ToolError) as exc:
        await read(component_core_client, "packages/nope.yaml")

    body = error_body(exc)
    assert body["error_code"] == "not_found"
    assert body["error"].startswith("File does not exist: packages/nope.yaml")
