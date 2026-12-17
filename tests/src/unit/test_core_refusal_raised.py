"""Core's WebSocket refusal reaches the caller as one coded error (issue #3372).

``run_ws_command`` raises ``HomeAssistantCommandError`` with Core's code where
``send_websocket_message`` returns the ``success``/``error`` envelope, and one
function maps Core's codes to HA-MCP's whichever path the refusal takes. Every
refusal here is Core's own, from ``lovelace`` set up or left out.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.exceptions import (
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client_error_responses import core_error_code, create_client_error_response
from ha_mcp.errors import ErrorCode
from ha_mcp.tools import tools_resources
from ha_mcp.tools.helpers import read_or_warn, ws_failure_code
from ha_mcp.tools.tools_resources import ResourceTools

from ._tool_errors import error_body

pytestmark = pytest.mark.usefixtures("hass")

_LIST = {"type": "lovelace/resources"}
_DELETE_UNKNOWN = {"type": "lovelace/resources/delete", "resource_id": "gone"}
_CREATE_INVALID = {
    "type": "lovelace/resources/create",
    "res_type": "bad",
    "url": "/x.js",
}


@pytest.fixture
async def storage_mode(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "lovelace", {})


async def test_a_refused_command_raises_with_cores_code_and_the_envelope_keeps_it(
    core_client: HomeAssistantClient,
) -> None:
    """Without ``lovelace`` Core knows no resource command."""
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(_LIST)
    envelope = await core_client.send_websocket_message(_LIST)

    assert refused.value.code == "unknown_command"
    assert envelope["success"] is False
    assert envelope["error_code"] == refused.value.code
    assert envelope["error"] == str(refused.value)


@pytest.mark.usefixtures("storage_mode")
async def test_an_answered_command_returns_cores_result(
    core_client: HomeAssistantClient,
) -> None:
    assert await core_client.run_ws_command(_LIST) == []


@pytest.mark.usefixtures("storage_mode")
async def test_the_not_found_core_sends_for_a_missing_item_is_kept(
    core_client: HomeAssistantClient,
) -> None:
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(_DELETE_UNKNOWN)

    assert refused.value.code == "not_found"


@pytest.mark.usefixtures("storage_mode")
async def test_an_expected_refusal_is_logged_quietly(
    core_client: HomeAssistantClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="ha_mcp.client.ws_command")

    with pytest.raises(HomeAssistantCommandError):
        await core_client.run_ws_command(
            _DELETE_UNKNOWN, expected_error_codes=frozenset({"not_found"})
        )

    (record,) = [
        r
        for r in caplog.records
        if r.name == "ha_mcp.client.ws_command"
        and "lovelace/resources/delete" in r.message
    ]
    assert record.levelname == "DEBUG"


# One row for each condition of ``core_error_code`` that decides a code (the
# ``invalid_`` prefix, the ``service_validation_error``/``not_supported``
# membership, the ``_not_found`` suffix), so a condition dropped from it fails
# here. ``invalid_format`` and ``unknown_command`` are codes Core sent for a
# real refusal; ``node_not_found`` is one the exception path coded
# ``SERVICE_CALL_FAILED``; ``None`` is the only row that reaches the
# ``code is not None`` guards.
@pytest.mark.parametrize(
    ("code", "kwargs", "expected"),
    [
        ("invalid_format", {}, ErrorCode.VALIDATION_INVALID_PARAMETER),
        ("service_validation_error", {}, ErrorCode.VALIDATION_INVALID_PARAMETER),
        ("timeout", {}, ErrorCode.TIMEOUT_OPERATION),
        (
            "not_found",
            {
                "translation_domain": "homeassistant",
                "translation_key": "service_not_found",
            },
            ErrorCode.SERVICE_NOT_FOUND,
        ),
        ("not_found", {"entity_id": "light.x"}, ErrorCode.ENTITY_NOT_FOUND),
        ("not_found", {}, ErrorCode.RESOURCE_NOT_FOUND),
        ("node_not_found", {}, ErrorCode.RESOURCE_NOT_FOUND),
        ("unauthorized", {}, ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS),
        ("unknown_command", {}, ErrorCode.SERVICE_CALL_FAILED),
        (None, {}, ErrorCode.SERVICE_CALL_FAILED),
    ],
)
def test_one_mapping_codes_each_kind_of_core_refusal(
    code: str | None, kwargs: dict[str, str], expected: ErrorCode
) -> None:
    assert core_error_code(code, **kwargs) is expected


@pytest.mark.usefixtures("storage_mode")
@pytest.mark.parametrize(
    "command",
    [_LIST | {"type": "lovelace/nothing"}, _DELETE_UNKNOWN, _CREATE_INVALID],
    ids=["unknown_command", "not_found", "invalid_format"],
)
async def test_the_reply_path_and_the_exception_path_code_a_refusal_alike(
    core_client: HomeAssistantClient, command: dict[str, str]
) -> None:
    """A tool that lets the refusal propagate and one that reads the envelope
    answer with the same HA-MCP code."""
    envelope = await core_client.send_websocket_message(command)
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(command)

    raised = create_client_error_response(refused.value, None)
    assert raised["error"]["code"] == ws_failure_code(envelope).value
    assert raised["ha_error_code"] == envelope["error_code"]


async def test_a_refusal_the_tool_does_not_catch_reaches_the_user_with_cores_code(
    core_client: HomeAssistantClient,
) -> None:
    """Listing resources without ``lovelace`` is refused, not an empty list."""
    with pytest.raises(ToolError) as refused:
        await ResourceTools(core_client).ha_config_list_dashboard_resources()

    assert error_body(refused)["ha_error_code"] == "unknown_command"


@pytest.mark.usefixtures("storage_mode")
async def test_a_listing_without_a_refusal_has_no_warning(
    core_client: HomeAssistantClient,
) -> None:
    result = await ResourceTools(core_client).ha_config_list_dashboard_resources()

    assert result["resources"] == []
    assert result["resource_mode"] == "storage"
    assert "warnings" not in result


async def test_read_or_warn_gives_the_default_and_cores_code_for_a_refusal(
    core_client: HomeAssistantClient,
) -> None:
    warnings: list[str] = []

    answer = await read_or_warn(
        core_client.run_ws_command(_LIST), ["default"], warnings, "the resource list"
    )

    assert answer == ["default"]
    (warning,) = warnings
    assert warning.startswith("Could not read the resource list: ")
    assert warning.endswith("(Core code: unknown_command)")


@pytest.mark.usefixtures("storage_mode")
async def test_read_or_warn_returns_the_answer_without_a_warning(
    core_client: HomeAssistantClient,
) -> None:
    warnings: list[str] = []

    answer = await read_or_warn(
        core_client.run_ws_command(_LIST), ["default"], warnings, "the resource list"
    )

    assert answer == []
    assert warnings == []


@pytest.mark.usefixtures("storage_mode")
async def test_a_refused_mode_read_is_a_warning_on_a_listing_that_is_otherwise_served(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core answers the resource list and refuses the mode read (an extra field
    breaks the command's schema), so the caller gets the list and the reason."""
    monkeypatch.setattr(
        tools_resources,
        "RESOURCE_MODE_COMMAND",
        {"type": "lovelace/info", "unexpected": 1},
    )

    result = await ResourceTools(core_client).ha_config_list_dashboard_resources()

    assert result["resources"] == []
    assert "resource_mode" not in result
    (warning,) = result["warnings"]
    assert warning.startswith("Could not read Lovelace's resource mode: ")
    assert warning.endswith("(Core code: invalid_format)")


@pytest.mark.usefixtures("storage_mode")
async def test_a_fault_on_this_side_of_a_render_raises_as_itself(
    core_client: HomeAssistantClient,
) -> None:
    """Variables that cannot be sent are a bug here, not a template error."""
    message = {
        "type": "render_template",
        "template": "{{ x }}",
        "variables": {"x": object()},
    }

    with pytest.raises(TypeError):
        await core_client.run_ws_command(message)


async def test_a_render_that_gets_no_verdict_times_out_without_a_lost_connection(
    core_client: HomeAssistantClient,
) -> None:
    """Without ``report_errors`` Core only logs a failed render and sends no
    verdict while the socket stays healthy."""
    message = {
        "type": "render_template",
        "template": "{{ 1 / 0 }}",
        "report_errors": False,
        "timeout": 1,
    }

    with pytest.raises(HomeAssistantCommandTimeout) as timed_out:
        await core_client.run_ws_command(message)

    assert not isinstance(timed_out.value, HomeAssistantConnectionError)


async def test_a_render_returns_cores_verdict_with_its_listeners(
    core_client: HomeAssistantClient,
) -> None:
    """The verdict is the render's result and the listeners Core reports for
    it, which a caller reads to know what re-renders the template."""
    message = {"type": "render_template", "template": "{{ states('light.x') }}"}

    verdict = await core_client.run_ws_command(message)

    assert verdict["success"] is True
    assert verdict["result"] == "unknown"
    assert verdict["listeners"]["entities"] == ["light.x"]


async def test_a_render_error_raises_as_a_refusal_coded_template_error(
    core_client: HomeAssistantClient,
) -> None:
    """Core answers a failed render with an error event, not an error code;
    the caller still gets a refusal it can code like any other."""
    message = {
        "type": "render_template",
        "template": "{{ 1 / 0 }}",
        "report_errors": True,
    }

    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(message)

    assert refused.value.code == "template_error"
    assert "division by zero" in str(refused.value)
