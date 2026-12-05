"""E2E: ha_set_integration(domain=...) without config reads a setup form.

A new flow without config starts the domain's config flow and submits
nothing: Core's first step comes back open with its flow_id, and flow_id with
menu_choice or abort=True continues or ends it. A flow Core aborts raises
with Core's reason, and, where Core's own flow tool formats the step (through
the component), its text, read here from Core's translations the way the
frontend looks it up (the abort's translation_domain, else the handler). An
entry_id alone opens the entry's options flow the same way;
ha_get_integration(include_flow="subentry") previews (and aborts) a config
subentry flow.
"""

from typing import Any

import pytest

from ...utilities.assertions import MCPAssertions, safe_call_tool
from ...utilities.forecast_solar import create_forecast_solar_entry
from ...utilities.topology import component_surface_available


def _fields(step: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """A form's fields by name: Core's formatted ``fields``, or its raw REST
    ``data_schema`` without the component."""
    fields = step.get("fields") or step.get("data_schema") or []
    return {f["name"]: f for f in fields}


async def _config_strings(
    ha_client, domain: str, category: str = "config"
) -> dict[str, str]:
    reply = await ha_client.send_websocket_message(
        {
            "type": "frontend/get_translations",
            "language": "en",
            "category": category,
            "integration": [domain],
        }
    )
    return reply["result"]["resources"]


@pytest.mark.asyncio
@pytest.mark.integrations
class TestIntegrationSetupSchema:
    async def test_group_setup_menu_then_the_light_form(self, mcp_client, ha_client):
        """A menu-first setup flow lists its branches; menu_choice with the
        flow_id opens one, one step per call."""
        strings = await _config_strings(ha_client, "group")
        expected_all = strings["component.group.config.step.light.data_description.all"]

        flow_id = None
        try:
            async with MCPAssertions(mcp_client) as mcp:
                menu = await mcp.call_tool_success(
                    "ha_set_integration", {"domain": "group"}
                )
                flow_id = menu["flow_id"]
                light = await mcp.call_tool_success(
                    "ha_set_integration",
                    {"domain": "group", "flow_id": flow_id, "menu_choice": "light"},
                )
        finally:
            if flow_id:
                await safe_call_tool(
                    mcp_client,
                    "ha_set_integration",
                    {"domain": "group", "flow_id": flow_id, "abort": True},
                )

        assert menu["step"]["type"] == "menu"
        assert "light" in menu["step"]["menu_options"]
        assert light["flow_id"] == flow_id
        assert (light["step"]["type"], light["step"]["step_id"]) == ("form", "light")
        fields = _fields(light["step"])
        assert "entities" in fields
        if component_surface_available():
            assert fields["all"]["description"] == expected_all

    async def test_single_instance_setup_flow_returns_cores_abort_text(
        self, mcp_client, ha_client
    ):
        """sun is already set up in the test instance, so Core aborts its flow;
        the error carries Core's reason, and its text where Core's own flow
        tool formats the step."""
        async with MCPAssertions(mcp_client) as mcp:
            entries = await mcp.call_tool_success(
                "ha_get_integration", {"domain": "sun"}
            )
            assert entries["entries"], "the test instance must have a sun entry"
            data = await mcp.call_tool_failure("ha_set_integration", {"domain": "sun"})

        # Core's own abort for the same request names where its text lives.
        core_abort = await ha_client.start_config_flow("sun")
        assert core_abort["type"] == "abort"
        text_domain = core_abort.get("translation_domain") or "sun"
        strings = await _config_strings(ha_client, text_domain)
        expected = strings[
            f"component.{text_domain}.config.abort.{core_abort['reason']}"
        ]

        assert data["reason"] == core_abort["reason"]
        if component_surface_available():
            assert data["description"] == expected

    async def test_an_entry_alone_reads_its_options_form(self, mcp_client):
        """The demo entry's options flow opens with form options_1; the flow
        stays open with its flow_id until aborted."""
        flow_id = aborted = None
        async with MCPAssertions(mcp_client) as mcp:
            listed = await mcp.call_tool_success(
                "ha_get_integration", {"domain": "demo"}
            )
            with_options = [e for e in listed["entries"] if e.get("supports_options")]
            assert with_options, f"no demo entry with options: {listed['entries']}"
            entry = with_options[0]
            try:
                data = await mcp.call_tool_success(
                    "ha_set_integration",
                    {"entry_id": entry["entry_id"]},
                )
                flow_id = data["flow_id"]
            finally:
                if flow_id:
                    aborted = await safe_call_tool(
                        mcp_client,
                        "ha_set_integration",
                        {
                            "entry_id": entry["entry_id"],
                            "flow_id": flow_id,
                            "abort": True,
                        },
                    )

        assert (data["step"]["type"], data["step"]["step_id"]) == ("form", "options_1")
        assert "bool" in _fields(data["step"])
        assert "entry" not in data
        # Only an open flow can be aborted.
        assert aborted and aborted.get("success") is True, aborted

    @pytest.mark.component_topology
    async def test_unknown_domain_fails_the_setup_form(self, mcp_client):
        """A domain Core has no config flow for has no setup form to describe.
        Core's flow tool names the domain; its REST route answers 404 without
        it."""
        formatted = component_surface_available()
        async with MCPAssertions(mcp_client) as mcp:
            failed = await mcp.call_tool_failure(
                "ha_set_integration",
                {"domain": "no_such_integration_xyz"},
                expected_error="no_such_integration_xyz" if formatted else None,
            )
        if not formatted:
            assert failed["core_error"]["status_code"] == 404, failed

    @pytest.mark.slow
    @pytest.mark.flaky(reruns=2, reruns_delay=10)
    async def test_a_subentry_preview_gives_cores_abort_and_the_reconfigure_form(
        self, mcp_client, ha_client
    ):
        """Forecast.Solar: a second plane needs an API key, so Core aborts that
        subentry flow and the preview is Core's abort; the existing plane's
        reconfigure flow opens with a form."""
        flow_done = await create_forecast_solar_entry(ha_client)
        assert flow_done.get("type") == "create_entry", flow_done
        entry_id = flow_done["result"]["entry_id"]
        try:
            strings = await _config_strings(
                ha_client, "forecast_solar", category="config_subentries"
            )
            reason = "api_key_required"
            expected = strings[
                f"component.forecast_solar.config_subentries.plane.abort.{reason}"
            ]
            async with MCPAssertions(mcp_client) as mcp:
                listed = await mcp.call_tool_success(
                    "ha_get_integration",
                    {"entry_id": entry_id, "include_subentries": True},
                )
                planes = [
                    s for s in listed["subentries"] if s.get("subentry_type") == "plane"
                ]
                assert len(planes) == 1, listed
                second_plane = await mcp.call_tool_success(
                    "ha_get_integration",
                    {
                        "entry_id": entry_id,
                        "include_flow": "subentry",
                        "subentry_type": "plane",
                    },
                )
                existing_plane = await mcp.call_tool_success(
                    "ha_get_integration",
                    {
                        "entry_id": entry_id,
                        "include_flow": "subentry",
                        "subentry_type": "plane",
                        "subentry_id": planes[0]["subentry_id"],
                    },
                )
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

        add_step = second_plane["flow_preview"]
        assert (add_step["type"], add_step["reason"]) == ("abort", reason)
        if component_surface_available():
            assert add_step["description"] == expected
        edit_form = existing_plane["flow_preview"]
        assert (edit_form["type"], edit_form["step_id"]) == ("form", "reconfigure")
        assert _fields(edit_form)
