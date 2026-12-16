"""Unit tests for RenamedToolAliasMiddleware.

Covers the window after a tool rename in which a client still calls the old
name from a catalog it has not re-listed: the call has to reach the current
tool, and the old name has to stay out of the catalog.
"""

import json
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.automation.trace import AutomationTrace
from homeassistant.components.trace import async_store_trace
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp import FastMCP
from ha_mcp._vendor.fastmcp.exceptions import NotFoundError, ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.renamed_tools import RENAMED_PARAMETERS
from ha_mcp.tool_catalog import catalog_endpoint
from ha_mcp.tools.renamed_tool_middleware import (
    RENAMED_TOOLS,
    RenamedToolAliasMiddleware,
)
from ha_mcp.tools.tools_entities import register_entity_tools
from ha_mcp.tools.validation_middleware import ValidationErrorMiddleware
from ha_mcp.transforms.categorized_search import CategorizedSearchTransform

from ._tool_errors import error_of


@pytest.fixture
async def registry_api(hass: HomeAssistant) -> None:
    """Core's config component, which serves ``config/entity_registry/get``."""
    assert await async_setup_component(hass, "config", {})


def _make_mcp() -> FastMCP:
    """A bare server carrying only the alias middleware and the renamed tools."""
    mcp = FastMCP("test")
    mcp.add_middleware(RenamedToolAliasMiddleware())

    @mcp.tool()
    async def ha_get_app(source: str = "installed") -> dict:
        return {"tool": "ha_get_app", "source": source}

    @mcp.tool()
    async def ha_manage_app(slug: str) -> dict:
        return {"tool": "ha_manage_app", "slug": slug}

    @mcp.tool()
    async def ha_manage_blueprints(
        action: str,
        domain: str = "automation",
        path: str | None = None,
        url: str | None = None,
    ) -> dict:
        return {
            "tool": "ha_manage_blueprints",
            "action": action,
            "domain": domain,
            "path": path,
            "url": url,
        }

    @mcp.tool()
    async def ha_get_entity(
        entity_id: str | None = None, exposed_to: str | None = None
    ) -> dict:
        return {
            "tool": "ha_get_entity",
            "entity_id": entity_id,
            "exposed_to": exposed_to,
        }

    @mcp.tool()
    async def ha_dev_manage_mcp_server(action: str) -> dict:
        return {"tool": "ha_dev_manage_mcp_server", "action": action}

    @mcp.tool()
    async def ha_config_get_automation(entity_id: str) -> dict:
        return {"tool": "ha_config_get_automation", "entity_id": entity_id}

    @mcp.tool()
    async def ha_config_remove_automation(entity_id: str) -> dict:
        return {"entity_id": entity_id, "warnings": ["Backup skipped."]}

    @mcp.tool()
    async def ha_get_automation_traces(entity_id: str) -> dict:
        return {"tool": "ha_get_automation_traces", "entity_id": entity_id}

    @mcp.tool()
    async def ha_call_service(
        domain: str | None = None,
        service: str | None = None,
        operations: list[dict] | None = None,
    ) -> dict:
        return {"tool": "ha_call_service", "domain": domain, "service": service}

    return mcp


# One valid call per retired name, in the retired signature.
_RETIRED_CALLS = {
    "ha_get_addon": {"source": "available"},
    "ha_manage_addon": {"slug": "core_ssh"},
    "ha_get_blueprint": {"path": "user/motion.yaml"},
    "ha_import_blueprint": {"url": "https://example.com/bp.yaml"},
    "ha_get_entity_exposure": {"assistant": "cloud.alexa"},
    "ha_dev_manage_server": {"action": "info"},
    "ha_dev_manage_settings": {"action": "list"},
    # #2632: the selector mode and its dry_run are gone and are not adapted;
    # the old name still dispatches, with the merged tool's signature.
    "ha_bulk_control": {"domain": "light", "service": "turn_on"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "current"), sorted(RENAMED_TOOLS.items()))
async def test_a_call_on_the_old_name_reaches_the_current_tool(old, current):
    """The rewrite happens before resolution, so the old name still dispatches."""
    result = await _make_mcp().call_tool(old, _RETIRED_CALLS[old])

    assert result.structured_content is not None
    assert result.structured_content["tool"] == current


@pytest.mark.asyncio
async def test_a_retired_bulk_selector_call_is_not_adapted():
    """#2632: only the name is mapped; the removed selector arguments are refused."""
    mcp = _make_mcp()
    mcp.add_middleware(ValidationErrorMiddleware())

    with pytest.raises(ToolError) as exc_info:
        await mcp.call_tool(
            "ha_bulk_control",
            {"selector": {"domain": "light"}, "action": "off", "dry_run": True},
        )

    assert "`selector`: unknown parameter" in str(exc_info.value)


@pytest.mark.asyncio
async def test_the_arguments_survive_the_rewrite():
    """Only the name is replaced — a dropped argument would be silent."""
    result = await _make_mcp().call_tool("ha_get_addon", {"source": "available"})

    assert result.structured_content["tool"] == "ha_get_app"
    assert result.structured_content["source"] == "available"


@pytest.mark.asyncio
async def test_the_old_names_stay_out_of_the_catalog():
    """The alias costs no catalog tokens: it is not a registered tool.

    A second, disabled tool would not serve as the alias either — FastMCP
    filters disabled tools out of resolution as well as out of the listing —
    so the aliases must not be registered at all.
    """
    mcp = _make_mcp()

    listed = {tool.name for tool in (await mcp.list_tools())}

    assert listed == {
        "ha_get_app",
        "ha_manage_app",
        "ha_manage_blueprints",
        "ha_get_entity",
        "ha_dev_manage_mcp_server",
        "ha_config_get_automation",
        "ha_config_remove_automation",
        "ha_get_automation_traces",
        "ha_call_service",
    }
    assert not listed & set(RENAMED_TOOLS)


@pytest.mark.asyncio
async def test_the_first_call_on_a_retired_name_is_audible(caplog):
    """An operator has to be able to see that a retired name is still in use.

    That observation is the only thing that could ever justify retiring the
    alias, and a per-call INFO line would be noise for a tool called in a
    loop — so the first call on each name announces itself and the rest drop
    to DEBUG.
    """
    mcp = _make_mcp()

    with caplog.at_level(logging.DEBUG, logger="ha_mcp.tools.renamed_tool_middleware"):
        await mcp.call_tool("ha_get_addon", {"source": "available"})
        await mcp.call_tool("ha_get_addon", {"source": "available"})
        await mcp.call_tool("ha_manage_addon", {"slug": "core_ssh"})

    levels = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "ha_mcp.tools.renamed_tool_middleware"
    ]

    assert [level for level, _ in levels] == [
        logging.INFO,
        logging.DEBUG,
        logging.INFO,
    ]
    assert "ha_get_addon" in levels[0][1] and "ha_get_app" in levels[0][1]
    assert "ha_manage_addon" in levels[2][1]


@pytest.mark.asyncio
async def test_an_unrelated_unknown_name_is_left_alone():
    """Only the mapped names are rewritten; everything else resolves as before."""
    with pytest.raises(NotFoundError):
        await _make_mcp().call_tool("ha_get_addon_typo", {})


@pytest.mark.asyncio
async def test_a_consolidated_tool_gets_the_action_its_old_signature_lacked():
    """#2329: ha_get_blueprint listed without a path and read with one;
    ha_import_blueprint always imported. The alias supplies the action."""
    mcp = _make_mcp()

    listed = await mcp.call_tool("ha_get_blueprint", {"domain": "script"})
    assert listed.structured_content["action"] == "list"
    assert listed.structured_content["domain"] == "script"

    read = await mcp.call_tool("ha_get_blueprint", {"path": "user/motion.yaml"})
    assert read.structured_content["action"] == "get"
    assert read.structured_content["path"] == "user/motion.yaml"

    imported = await mcp.call_tool(
        "ha_import_blueprint", {"url": "https://example.com/bp.yaml"}
    )
    assert imported.structured_content["action"] == "import"
    assert imported.structured_content["url"] == "https://example.com/bp.yaml"


@pytest.mark.asyncio
async def test_a_call_with_a_retired_parameter_name_reaches_the_tool():
    """9.1.0 renamed `identifier` to `entity_id` on the automation tools. A
    client still holding the older tool list sends the old name and could not
    call them at all (#2968, #2978)."""
    result = await _make_mcp().call_tool(
        "ha_config_get_automation", {"identifier": "automation.morning"}
    )

    assert result.structured_content["tool"] == "ha_config_get_automation"
    assert result.structured_content["entity_id"] == "automation.morning"


@pytest.mark.asyncio
async def test_a_retired_parameter_name_does_not_override_the_current_one():
    """A call that carries both names knows the current signature, so the
    stray old name is rejected like any other unknown argument instead of
    replacing the value the caller sent under the current name."""
    mcp = _make_mcp()
    mcp.add_middleware(ValidationErrorMiddleware())

    with pytest.raises(ToolError) as exc_info:
        await mcp.call_tool(
            "ha_config_get_automation",
            {"entity_id": "automation.morning", "identifier": "automation.night"},
        )

    assert "`identifier`: unknown parameter" in str(exc_info.value)


@pytest.mark.asyncio
async def test_the_first_call_with_a_retired_parameter_name_is_audible(caplog):
    """The alias hides the stale tool list from the client, so the server log
    is the only place that shows a client is still sending the old name."""
    mcp = _make_mcp()

    with caplog.at_level(logging.DEBUG, logger="ha_mcp.tools.renamed_tool_middleware"):
        await mcp.call_tool("ha_config_get_automation", {"identifier": "automation.a"})
        await mcp.call_tool("ha_config_get_automation", {"identifier": "automation.b"})
        await mcp.call_tool("ha_config_get_automation", {"entity_id": "automation.c"})

    records = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "ha_mcp.tools.renamed_tool_middleware"
    ]

    assert [level for level, _ in records] == [logging.INFO, logging.DEBUG]
    assert "identifier" in records[0][1] and "entity_id" in records[0][1]
    assert "ha_config_get_automation" in records[0][1]


def test_every_tool_that_renamed_identifier_keeps_it_callable():
    """The three automation tools took the rename together; a client with the
    old list calls all three."""
    assert {
        tool
        for tool, renames in RENAMED_PARAMETERS.items()
        if renames.get("identifier") == "entity_id"
    } == {
        "ha_config_get_automation",
        "ha_config_set_automation",
        "ha_config_remove_automation",
    }


@pytest.mark.asyncio
async def test_the_registered_trace_tool_resolves_automation_id(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    registry_api: None,
) -> None:
    """A cached client's automation_id reaches the real trace tool and lists runs."""
    from ha_mcp.tools.tools_traces import register_trace_tools

    assert await async_setup_component(hass, "trace", {})
    entity_registry.async_get_or_create(
        "automation", "test", "uid_1", suggested_object_id="trace"
    )
    trace = AutomationTrace("uid_1", {"alias": "Trace capture"}, None, Context())
    trace.run_id = "r1"
    trace.finished()
    async_store_trace(hass, trace, stored_traces=10)

    mcp = FastMCP("test")
    mcp.add_middleware(RenamedToolAliasMiddleware())
    register_trace_tools(mcp, core_client)

    result = await mcp.call_tool(
        "ha_get_automation_traces", {"automation_id": "automation.trace"}
    )

    data = result.structured_content
    assert data["entity_id"] == "automation.trace"
    assert "automation_id" not in data
    assert data["traces"][0]["run_id"] == "r1"
    text = json.loads(result.content[0].text)
    assert "automation_id" not in text


@pytest.mark.asyncio
async def test_current_trace_call_omits_legacy_automation_id():
    """A caller on the current parameter does not receive the retired field."""
    result = await _make_mcp().call_tool(
        "ha_get_automation_traces", {"entity_id": "automation.trace"}
    )

    assert "automation_id" not in result.structured_content
    text = json.loads(result.content[0].text)
    assert "automation_id" not in text


@pytest.mark.asyncio
async def test_the_trace_tool_keeps_automation_id_callable():
    """The trace tool renamed automation_id; a cached client still sends it."""
    result = await _make_mcp().call_tool(
        "ha_get_automation_traces", {"automation_id": "automation.trace"}
    )

    assert result.structured_content["tool"] == "ha_get_automation_traces"
    assert result.structured_content["entity_id"] == "automation.trace"
    assert any(
        "automation_id" in warning for warning in result.structured_content["warnings"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments", "old", "new"),
    [
        ("ha_get_addon", {"source": "available"}, "ha_get_addon", "ha_get_app"),
        (
            "ha_config_get_automation",
            {"identifier": "automation.morning"},
            "identifier",
            "entity_id",
        ),
    ],
)
async def test_a_call_served_through_an_old_name_says_the_tool_list_is_stale(
    tool, arguments, old, new
):
    """The alias makes the call work, so the rejection that used to point at
    the stale list never happens; the result has to say it instead, in the
    structured content and in the text a client without it reads."""
    result = await _make_mcp().call_tool(tool, arguments)

    for payload in (result.structured_content, json.loads(result.content[0].text)):
        (warning,) = payload["warnings"]
        assert f"`{old}`" in warning and f"`{new}`" in warning
        assert "tool list" in warning and "new conversation" in warning


@pytest.mark.asyncio
async def test_a_call_on_the_current_names_carries_no_stale_list_warning():
    result = await _make_mcp().call_tool(
        "ha_config_get_automation", {"entity_id": "automation.morning"}
    )

    assert "warnings" not in result.structured_content


@pytest.mark.asyncio
async def test_the_stale_list_warning_keeps_the_tools_own_warnings():
    result = await _make_mcp().call_tool(
        "ha_config_remove_automation", {"identifier": "automation.morning"}
    )

    warnings = result.structured_content["warnings"]
    assert warnings[0] == "Backup skipped."
    assert len(warnings) == 2 and "`identifier`" in warnings[1]


# The retired exposure call with an entity_id, in each shape it reaches the
# server: by name, through the read proxy, and double-wrapped in the proxy.
_EXPOSURE_CALL_SHAPES = {
    "by_name": lambda args: ("ha_get_entity_exposure", args),
    "proxy": lambda args: (
        "ha_call_read_tool",
        {"name": "ha_get_entity_exposure", "arguments": args},
    ),
    "double_wrapped": lambda args: (
        "ha_call_read_tool",
        {
            "name": "ha_call_read_tool",
            "arguments": {"name": "ha_get_entity_exposure", "arguments": args},
        },
    ),
}


@pytest.fixture
async def exposure_mcp(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> AsyncIterator[FastMCP]:
    """The real ha_get_entity behind the alias and the search proxies."""
    for domain in ("config", "homeassistant"):
        assert await async_setup_component(hass, domain, {})
    er.async_get(hass).async_get_or_create(
        "light", "demo", "lamp", suggested_object_id="lamp"
    )
    mcp = FastMCP("test")
    mcp.add_middleware(RenamedToolAliasMiddleware(get_client=lambda: core_client))
    register_entity_tools(mcp, core_client)
    mcp.add_transform(CategorizedSearchTransform(get_client=lambda: core_client))
    with catalog_endpoint("search"):
        yield mcp


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(_EXPOSURE_CALL_SHAPES))
async def test_core_judges_the_retired_assistant_sent_with_an_entity_id(
    exposure_mcp: FastMCP, shape: str
) -> None:
    """The old tool refused an unknown assistant next to an entity_id;
    ha_get_entity has no place for the name, so Core judges it first."""
    with pytest.raises(ToolError) as exc_info:
        await exposure_mcp.call_tool(
            *_EXPOSURE_CALL_SHAPES[shape](
                {"entity_id": "light.lamp", "assistant": "bogus"}
            )
        )

    assert error_of(exc_info)["code"] == "VALIDATION_INVALID_PARAMETER"


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(_EXPOSURE_CALL_SHAPES))
async def test_no_answer_to_the_assistant_check_is_a_structured_error(
    exposure_mcp: FastMCP,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    monkeypatch.setattr(
        core_client,
        "send_websocket_message",
        AsyncMock(side_effect=HomeAssistantConnectionError("connection lost")),
    )

    with pytest.raises(ToolError) as exc_info:
        await exposure_mcp.call_tool(
            *_EXPOSURE_CALL_SHAPES[shape](
                {"entity_id": "light.lamp", "assistant": "conversation"}
            )
        )

    body = json.loads(str(exc_info.value))
    assert body["error"]["code"] == "CONNECTION_FAILED"
    # The check's own error, not ha_get_entity's read failing the same way.
    assert body["assistant"] == "conversation"


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(_EXPOSURE_CALL_SHAPES))
async def test_a_retired_entity_read_without_an_assistant_reads_the_entity(
    exposure_mcp: FastMCP, shape: str
) -> None:
    result = await exposure_mcp.call_tool(
        *_EXPOSURE_CALL_SHAPES[shape]({"entity_id": "light.lamp"})
    )

    assert result.structured_content["entity_entry"]["entity_id"] == "light.lamp"


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(_EXPOSURE_CALL_SHAPES))
async def test_a_known_retired_assistant_with_an_entity_id_reads_the_entity(
    exposure_mcp: FastMCP, shape: str
) -> None:
    result = await exposure_mcp.call_tool(
        *_EXPOSURE_CALL_SHAPES[shape](
            {"entity_id": "light.lamp", "assistant": "conversation"}
        )
    )

    assert result.structured_content["entity_entry"]["entity_id"] == "light.lamp"
