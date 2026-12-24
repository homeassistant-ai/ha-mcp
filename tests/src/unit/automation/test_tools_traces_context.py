"""Context-id lookup tests for ha_get_automation_traces, on real Core.

The runs are real ``AutomationTrace`` objects stored through Core's
``async_store_trace`` and read back over the server's own client. Without the
component, Core's ``trace/contexts`` map is the only source: it holds each run's
own ``context.id``, never the context that triggered it, so a triggering
(parent) context is a not-found naming the component. The component path is
covered in ``test_tools_traces_context_component.py``.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.websocket_api.const import ERR_HOME_ASSISTANT_ERROR
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.tools_traces import TraceTools
from ha_mcp.tools.trace_lookup import resolve_global_context

from .._command_faults import registry_lookup_failing
from .._tool_errors import rejected_call_body
from .._trace_fixtures import automation_run, store_runs
from .._trace_fixtures import trace_store as trace_store

pytestmark = pytest.mark.usefixtures("trace_store")


class TestNoComponentContextLookup:
    """Core's own-context map, with the component absent."""

    async def test_the_own_context_map_resolves_the_run(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """Core's map holds each run's own context id and its trace key."""
        await store_runs(hass, automation_run("r1", context_id="ctx-1"))

        match = await resolve_global_context(core_client, "ctx-1")

        assert match.run_id == "r1"
        assert match.match == "trace"
        assert match.scanned == 0
        assert (match.domain, match.item_id) == ("automation", "uid_1")

    async def test_a_parent_context_is_not_found_with_a_component_hint(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """Core cannot resolve a triggering context, and no scan guesses it."""
        await store_runs(
            hass, automation_run("r1", context_id="own-1", parent_id="parent-1")
        )

        with pytest.raises(ToolError) as exc_info:
            await TraceTools(core_client).ha_get_automation_traces(
                context_id="parent-1"
            )

        error = json.loads(str(exc_info.value))
        assert error["error"]["code"] == "RESOURCE_NOT_FOUND"
        assert error["scanned"] == 0
        hints = " ".join(error["error"]["suggestions"])
        assert COMPONENT_INSTALL_HINT in hints
        assert "parent" in hints

    @pytest.mark.parametrize(
        "selectors",
        [
            pytest.param(
                {"entity_id": "automation.test", "context_id": "missing"},
                id="entity",
            ),
            pytest.param(
                {"domain": "automation", "item_id": "uid_1", "context_id": "missing"},
                id="domain-and-item",
            ),
            pytest.param({"context_id": "missing"}, id="global"),
        ],
    )
    async def test_an_unknown_context_is_not_found(
        self, core_client: HomeAssistantClient, selectors: dict[str, Any]
    ) -> None:
        """Every selector entry point reports the same not-found hint."""
        with pytest.raises(ToolError) as exc_info:
            await TraceTools(core_client).ha_get_automation_traces(**selectors)

        error = json.loads(str(exc_info.value))
        assert error["error"]["code"] == "RESOURCE_NOT_FOUND"
        hints = " ".join(error["error"]["suggestions"])
        assert "component" in hints and "parent" in hints

    async def test_a_context_from_the_other_domain_is_rejected(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """Core's map says which domain owns the run, so ``script`` is refused."""
        await store_runs(hass, automation_run("r1", context_id="ctx-1"))

        with pytest.raises(ToolError) as exc_info:
            await TraceTools(core_client).ha_get_automation_traces(
                context_id="ctx-1", domain="script"
            )

        error = json.loads(str(exc_info.value))
        assert error["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
        assert error["context_id"] == "ctx-1"
        assert error["domain"] == "script"

    async def test_domain_and_item_scope_the_context_to_that_item(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """domain+item_id+context_id asks Core only about that trace key."""
        await store_runs(hass, automation_run("r1", context_id="ctx-1"))

        with pytest.raises(ToolError) as exc_info:
            await TraceTools(core_client).ha_get_automation_traces(
                domain="automation", item_id="uid_9", context_id="ctx-1"
            )

        error = json.loads(str(exc_info.value))
        assert error["error"]["code"] == "RESOURCE_NOT_FOUND"
        assert error["item_id"] == "uid_9"


class TestTraceSelectorValidation:
    """Selector combinations are checked before the tool reads anything."""

    @pytest.mark.parametrize(
        "selectors",
        [
            pytest.param(
                {
                    "entity_id": "automation.test",
                    "run_id": "r1",
                    "context_id": "ctx-1",
                },
                id="run-and-context",
            ),
            pytest.param(
                {"entity_id": "automation.test", "context_id": "   "},
                id="empty-context",
            ),
            pytest.param(
                {"item_id": "uid_1", "run_id": "r1"},
                id="item-without-domain",
            ),
            pytest.param(
                {
                    "entity_id": "automation.test",
                    "domain": "automation",
                    "item_id": "uid_1",
                },
                id="entity-and-item",
            ),
            pytest.param({"run_id": "r1"}, id="run-without-target"),
            pytest.param({}, id="no-selector"),
        ],
    )
    async def test_a_rejected_selector_never_reaches_the_client(
        self,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
        selectors: dict[str, Any],
    ) -> None:
        """The client would report a dead transport, so a validation error
        proves no request was made."""
        monkeypatch.setattr(
            core_client,
            "run_ws_command",
            AsyncMock(side_effect=HomeAssistantConnectionError("no answer")),
        )

        with pytest.raises(ToolError) as exc_info:
            await TraceTools(core_client).ha_get_automation_traces(**selectors)

        error = json.loads(str(exc_info.value))
        assert error["error"]["code"] == "VALIDATION_INVALID_PARAMETER"

    async def test_an_entity_of_a_domain_without_traces_gets_cores_refusal(
        self, core_client: HomeAssistantClient
    ) -> None:
        """Core, not the tool, knows which domains keep traces."""
        with pytest.raises(HomeAssistantCommandError) as refused:
            await core_client.run_ws_command(
                {"type": "trace/list", "domain": "sensor", "item_id": "test"}
            )

        with pytest.raises(ToolError) as exc_info:
            await TraceTools(core_client).ha_get_automation_traces(
                entity_id="sensor.test"
            )

        error = json.loads(str(exc_info.value))
        assert error["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
        assert error["ha_error_code"] == refused.value.code


class TestDetailLogbook:
    """A resolved run keeps its trace when the optional logbook read misbehaves."""

    @pytest.mark.parametrize(
        "error",
        [
            ToolError("logbook timed out"),
            HomeAssistantConnectionError("REST logbook unavailable"),
        ],
    )
    async def test_a_failed_logbook_read_keeps_the_trace_with_a_warning(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        error: Exception,
    ) -> None:
        """The run's trace is already in hand, so a logbook failure is a warning."""
        await store_runs(hass, automation_run("r1", context_id="ctx-1"))

        with patch(
            "ha_mcp.tools.tools_traces.fetch_trace_logbook",
            AsyncMock(side_effect=error),
        ):
            result = await TraceTools(core_client).ha_get_automation_traces(
                domain="automation",
                item_id="uid_1",
                run_id="r1",
                sections="trace,logbook",
            )

        assert result["trace"]["action/0"][0]["path"] == "action/0"
        assert result["logbook_entries"] == []
        assert any("logbook unavailable" in warning for warning in result["warnings"])


@pytest.mark.parametrize("selector", [{}, {"run_id": "r1"}], ids=["list", "detail"])
async def test_a_failed_registry_read_is_not_an_entity_without_traces(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    selector: dict[str, str],
) -> None:
    """Core keeps the runs under the unique_id: asked under the object id it
    answers an empty list, which tells the user the automation never ran."""
    entity_registry.async_get_or_create(
        "automation", "automation", "uid_1", suggested_object_id="morning"
    )
    await store_runs(hass, automation_run("r1", context_id="ctx-1"))

    with registry_lookup_failing(hass):
        body = await rejected_call_body(
            TraceTools(core_client).ha_get_automation_traces(
                entity_id="automation.morning", **selector
            )
        )

    assert body["ha_error_code"] == ERR_HOME_ASSISTANT_ERROR


async def test_an_empty_domain_is_refused_not_read_as_automations(
    core_client: HomeAssistantClient,
) -> None:
    body = await rejected_call_body(
        TraceTools(core_client).ha_get_automation_traces(domain="")
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
