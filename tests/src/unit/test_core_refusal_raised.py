"""Core's WebSocket refusal reaches the caller as one coded error (issue #3372).

``run_ws_command`` raises ``HomeAssistantCommandError`` with Core's code, and
one function maps Core's codes to HA-MCP's whichever path the refusal takes.
Every refusal here is Core's own: from ``lovelace`` set up or left out, and in
the mapping table from the command each row sends.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.websocket_api.const import (
    ERR_INVALID_FORMAT,
    ERR_NOT_FOUND,
    ERR_UNKNOWN_COMMAND,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceNotFound
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.exceptions import (
    NO_ANSWER_ERRORS,
    HomeAssistantCommandError,
    TemplateRenderTimeout,
)
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client_error_responses import create_client_error_response
from ha_mcp.errors import ErrorCode
from ha_mcp.tools import tools_resources
from ha_mcp.tools.core_refusals import (
    core_refusal_fields,
    raise_core_refusal,
    refusal_code,
)
from ha_mcp.tools.helpers import read_or_warn
from ha_mcp.tools.tools_resources import ResourceTools
from ha_mcp.tools.tools_service import ServiceTools

from ._tool_errors import error_body, rejected_call_body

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


async def test_a_refused_command_raises_with_cores_code(
    core_client: HomeAssistantClient,
) -> None:
    """Without ``lovelace`` Core knows no resource command."""
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(_LIST)

    assert refused.value.code == ERR_UNKNOWN_COMMAND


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
            _DELETE_UNKNOWN, expected_error_codes=frozenset({ERR_NOT_FOUND})
        )

    (record,) = [
        r
        for r in caplog.records
        if r.name == "ha_mcp.client.ws_command"
        and "lovelace/resources/delete" in r.message
    ]
    assert record.levelname == "DEBUG"


_ENTITY_GET = {"type": "config/entity_registry/get", "entity_id": "light.nowhere"}


# One row per condition of ``core_error_code`` that Core meets here: the
# ``invalid_`` prefix, ``service_validation_error``, the service, entity and
# plain ``not_found``, ``unauthorized`` and the fallback. The other conditions
# have their test where Core sends their code: ``timeout`` in
# test_tools_calendar_rrule.py, ``not_supported`` in test_tools_todo.py (a move
# on a list without reordering), Matter's ``node_not_found`` (the
# ``_not_found`` suffix) in radio/test_radio_management.py, Assist's hyphenated
# ``pipeline-not-found`` in test_tools_assist_pipeline_run.py, and no code at
# all in test_tool_error_signaling.py.
@pytest.mark.parametrize(
    ("message", "entity_id", "admin", "expected"),
    [
        (
            {"type": "get_states", "unexpected": 1},
            None,
            True,
            ErrorCode.VALIDATION_INVALID_PARAMETER,
        ),
        (
            {
                "type": "call_service",
                "domain": "input_select",
                "service": "select_option",
                "target": {"entity_id": "input_select.choice"},
                "service_data": {"option": "c"},
            },
            None,
            True,
            ErrorCode.VALIDATION_INVALID_PARAMETER,
        ),
        (
            {"type": "call_service", "domain": "light", "service": "no_such_action"},
            None,
            True,
            ErrorCode.SERVICE_NOT_FOUND,
        ),
        (_ENTITY_GET, "light.nowhere", True, ErrorCode.ENTITY_NOT_FOUND),
        (_ENTITY_GET, None, True, ErrorCode.RESOURCE_NOT_FOUND),
        (
            {"type": "config/auth/list"},
            None,
            False,
            ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS,
        ),
        (_LIST, None, True, ErrorCode.SERVICE_CALL_FAILED),
    ],
    ids=[
        "bad schema",
        "service validation",
        "missing action",
        "unknown entity",
        "unknown item",
        "admin-only command",
        "unknown command",
    ],
)
async def test_one_mapping_codes_each_kind_of_core_refusal(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    read_only_client: HomeAssistantClient,
    message: dict[str, Any],
    entity_id: str | None,
    admin: bool,
    expected: ErrorCode,
) -> None:
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(
        hass, "input_select", {"input_select": {"choice": {"options": ["a", "b"]}}}
    )
    client = core_client if admin else read_only_client
    with pytest.raises(HomeAssistantCommandError) as refused:
        await client.run_ws_command(message)

    assert refusal_code(refused.value, entity_id) is expected


@pytest.mark.usefixtures("storage_mode")
@pytest.mark.parametrize(
    "command",
    [
        _LIST | {"type": "lovelace/nothing"},
        _DELETE_UNKNOWN,
        _CREATE_INVALID,
        {"type": "call_service", "domain": "light", "service": "no_such_action"},
    ],
    ids=["unknown_command", "not_found", "invalid_format", "service_not_found"],
)
async def test_a_refusal_is_coded_alike_caught_or_left_to_propagate(
    core_client: HomeAssistantClient, command: dict[str, str]
) -> None:
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(command)

    propagated = create_client_error_response(refused.value, None)
    with pytest.raises(ToolError) as caught:
        raise_core_refusal("The call failed", refused.value)

    body = error_body(caught)
    assert body["error"]["code"] == propagated["error"]["code"]
    assert body["ha_error_code"] == propagated["ha_error_code"] == refused.value.code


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
    assert "the resource list" in warning
    assert "Unknown command" in warning
    assert ERR_UNKNOWN_COMMAND in warning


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
    assert "Lovelace's resource mode" in warning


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


async def test_a_render_that_gets_no_verdict_is_not_a_lost_connection(
    core_client: HomeAssistantClient,
) -> None:
    """Without ``report_errors`` Core only logs a failed render and sends no
    verdict while the socket stays healthy, so a handler of
    ``NO_ANSWER_ERRORS`` must not catch it."""
    message = {
        "type": "render_template",
        "template": "{{ 1 / 0 }}",
        "report_errors": False,
        "timeout": 1,
    }

    with pytest.raises(TemplateRenderTimeout) as timed_out:
        await core_client.run_ws_command(message)

    assert not isinstance(timed_out.value, NO_ANSWER_ERRORS)


async def test_a_render_returns_cores_verdict_with_its_listeners(
    core_client: HomeAssistantClient,
) -> None:
    """The verdict is the render's result and the listeners Core reports for
    it, which a caller reads to know what re-renders the template."""
    message = {"type": "render_template", "template": "{{ states('light.x') }}"}

    verdict = await core_client.run_ws_command(message)

    assert verdict.keys() == {"result", "listeners"}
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


async def test_a_render_command_core_refuses_keeps_cores_code(
    core_client: HomeAssistantClient,
) -> None:
    """Core rejects the command itself here (its schema takes no list), which
    is no error in the template."""
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(
            {"type": "render_template", "template": ["{{ 1 }}"]}
        )

    assert refused.value.code == ERR_INVALID_FORMAT


async def test_a_raised_refusal_carries_cores_code_and_translation_fields(
    core_client: HomeAssistantClient,
) -> None:
    """The frontend localizes a refusal from its translation key, domain and
    placeholders; the message alone is English."""
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(
            {"type": "call_service", "domain": "no_such_domain", "service": "act"}
        )
    core = ServiceNotFound("no_such_domain", "act")

    with pytest.raises(ToolError) as exc_info:
        raise_core_refusal("The call failed", refused.value, {"asked": "act"})

    body = error_body(exc_info)
    assert body["asked"] == "act"
    assert {key: body[key] for key in core_refusal_fields(refused.value)} == {
        "ha_error_code": ERR_NOT_FOUND,
        "translation_key": core.translation_key,
        "translation_domain": core.translation_domain,
        "translation_placeholders": core.translation_placeholders,
    }


async def test_a_refusal_without_translation_fields_carries_only_the_code(
    core_client: HomeAssistantClient,
) -> None:
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command({"type": "no_such/command"})

    assert core_refusal_fields(refused.value) == {"ha_error_code": ERR_UNKNOWN_COMMAND}


async def test_a_raw_command_core_refuses_keeps_its_code(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """A malformed command is an input error, not a failed service."""
    assert await async_setup_component(hass, "repairs", {})

    body = await rejected_call_body(
        ServiceTools(core_client).ha_call_service(
            ws_command="repairs/ignore_issue", data={"domain": "sun"}
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert body["ha_error_code"] == ERR_INVALID_FORMAT


async def test_an_event_core_refuses_keeps_its_code(
    core_client: HomeAssistantClient,
) -> None:
    name = "x" * 65
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command({"type": "fire_event", "event_type": name})

    body = await rejected_call_body(ServiceTools(core_client).ha_call_event(name))

    assert body["ha_error_code"] == refused.value.code


async def test_a_raw_render_without_a_verdict_does_not_blame_the_connection(
    core_client: HomeAssistantClient,
) -> None:
    body = await rejected_call_body(
        ServiceTools(core_client).ha_call_service(
            ws_command="render_template",
            data={"template": "{{ 1/0 }}", "report_errors": False, "timeout": 1},
        )
    )

    assert body["error"]["code"] == "TIMEOUT_OPERATION"
    assert "report_errors=true" in body["error"]["message"]
    assert "timeout_seconds" not in body
    assert "connection" not in str(body["error"]).lower()
