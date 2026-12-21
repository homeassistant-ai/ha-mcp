"""The component version the server needs: its own.

The component and the server ship in lockstep, so the server compares the
component's version with its own, and a component of any other version is
refused until it is updated.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import component_api, tools_filesystem
from ha_mcp.tools.component_advice import raise_component_unusable
from ha_mcp.tools.component_api import ComponentCaps
from ha_mcp.tools.util_helpers import unwrap_service_response

from ._file_services import make_file_service
from ._tool_errors import error_of


def test_the_server_needs_the_version_the_component_ships_with() -> None:
    """An unstamped branch reports the last release for both sides."""
    from custom_components.ha_mcp_tools import const

    assert const.COMPONENT_VERSION == component_api.SERVER_VERSION


async def test_a_refused_component_works_again_once_it_is_updated(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every call is refused while the component's version differs, and the
    refusal is not remembered: the update the error asks for is enough, with
    no restart of the server. Core sets up the File & YAML Tools entry, which
    reports the component's own version; the server's is raised above it, as
    on a server one release ahead, and put back, as after the update."""
    await make_file_service(hass)
    await hass.async_add_executor_job(Path(hass.config.path("www")).mkdir)
    released = component_api.SERVER_VERSION
    ahead = f"{int(released.split('.')[0]) + 1}.0.0"

    with monkeypatch.context() as server_ahead:
        server_ahead.setattr(tools_filesystem, "SERVER_VERSION", ahead)
        server_ahead.setattr(component_api, "SERVER_VERSION", ahead)
        for _ in range(2):
            with pytest.raises(ToolError) as exc:
                await tools_filesystem.call_mcp_tools_service(
                    core_client, "list_files", {"path": "www"}
                )

    error = error_of(exc)
    assert error["code"] == "COMPONENT_OUTDATED"
    assert released in error["message"] and ahead in error["message"]

    listing = await tools_filesystem.call_mcp_tools_service(
        core_client, "list_files", {"path": "www"}
    )
    assert unwrap_service_response(listing)["success"] is True


@pytest.mark.parametrize(
    ("version", "code"),
    [
        (None, "COMPONENT_NOT_INSTALLED"),
        ("0.0.0", "COMPONENT_OUTDATED"),
        (component_api.SERVER_VERSION, "COMPONENT_COMMAND_FAILED"),
    ],
    ids=["no-component", "other-version", "same-version"],
)
def test_an_unusable_component_is_refused_with_the_code_its_advice_follows(
    version: str | None, code: str
) -> None:
    """A missing component is told to install, one of another version to
    update, and the code says which; one of the server's version failed the
    command."""
    caps = (
        None
        if version is None
        else ComponentCaps(schema_version=1, component_version=version, limits={})
    )

    with pytest.raises(ToolError) as refused:
        raise_component_unusable(caps, "the read is unavailable")

    assert error_of(refused)["code"] == code
