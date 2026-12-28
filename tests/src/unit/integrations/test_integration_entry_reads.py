"""What ha_get_integration reads beside an entry's row, the entry settings and
discovered-flow writes of ha_set_integration, the subentry rename of
ha_config_set_helper, and the config flow sections of ha_get_system_health.

Every flow, entry and registry row is Core's, set up on the test integrations
of ``_integration_flow_steps_core``. An entry's health is rated by the
installed frontend's own function, which the component runs: the integration
health dialog arrives with Home Assistant 2026.12, so the stable lane's
frontend has none.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import SOURCE_IGNORE, ConfigSubentryDataWithId
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ha_mcp.tools.integration_entry_health import NEEDS_COMPONENT
from ha_mcp.tools.integration_entry_settings import send_settings_write
from ha_mcp.tools.tools_config_helpers import HelperConfigTools
from ha_mcp.tools.tools_integrations import IntegrationTools
from ha_mcp.tools.tools_system import SystemTools

from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._command_faults import (
    before_handling,
    dropped_on,
    pooled_socket,
    registry_lookup_failing,
)
from .._tool_errors import rejected_call_body
from ._integration_flow_steps_core import (
    DISCOVERED,
    MENU,
    STEPS,
    config_flow_ids,
    start_discovery,
    start_reauth,
)
from ._integration_flow_steps_core import annex as annex
from ._integration_flow_steps_core import flow_tools as flow_tools
from ._integration_flow_steps_core import hub as hub


@pytest.fixture(autouse=True)
async def dialog_sources(hass: HomeAssistant) -> None:
    """Core's search/related, Repairs and system log, which the entry reads
    use, and (``llm``) Core's own flow tools."""
    for component in ("search", "repairs", "system_log", "llm"):
        assert await async_setup_component(hass, component, {})


def _relay(hass: HomeAssistant) -> str:
    """The entity_id Core gave the hub's relay."""
    entity_id = er.async_get(hass).async_get_entity_id("switch", STEPS, "relay")
    assert entity_id is not None
    return entity_id


async def test_an_entry_read_shows_its_reauth_flow_and_manifest(
    hass: HomeAssistant,
    flow_tools: IntegrationTools,
    hub: MockConfigEntry,
    annex: MockConfigEntry,
) -> None:
    """A pending re-authentication shows on the entry it is for, never on
    another entry of the same integration."""
    flow_id = await start_reauth(hass, hub)

    read = await flow_tools.ha_get_integration(entry_id=hub.entry_id)
    other = await flow_tools.ha_get_integration(entry_id=annex.entry_id)

    assert [flow["flow_id"] for flow in read["flows_in_progress"]] == [flow_id]
    assert other["flows_in_progress"] == []
    assert read["manifest"]["domain"] == STEPS
    assert "related" not in read


async def test_include_related_is_cores_related_answer(
    hass: HomeAssistant, flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    read = await flow_tools.ha_get_integration(
        entry_id=hub.entry_id, include_related=True
    )

    assert read["related"]["entity"] == [_relay(hass)]
    assert len(read["related"]["device"]) == 1


@pytest.mark.usefixtures("fresh_card_state")
async def test_include_health_is_the_frontends_rating(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    flow_tools: IntegrationTools,
    hub: MockConfigEntry,
) -> None:
    """The hub's relay has no state, Core asks for the hub's credentials and
    its integration logged an error."""
    flow_id = await start_reauth(hass, hub)
    logging.getLogger(f"homeassistant.components.{STEPS}").error("Lost the hub")
    await hass.async_block_till_done()

    read = await IntegrationTools(component_core_client).ha_get_integration(
        entry_id=hub.entry_id, include_health=True
    )

    health = read["health"]
    assert [e["entity_id"] for e in health["entities"]["unavailable"]] == [_relay(hass)]
    assert [f["flow_id"] for f in health["flows"]["flows"]] == [flow_id]
    assert health["logs"]["errors"] == 1
    assert health["status"] == "error"


@pytest.mark.usefixtures("fresh_card_state")
async def test_health_counts_an_open_repair_of_the_integration(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    flow_tools: IntegrationTools,
    hub: MockConfigEntry,
) -> None:
    ir.async_create_issue(
        hass,
        STEPS,
        "relay_broken",
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="relay_broken",
    )

    read = await IntegrationTools(component_core_client).ha_get_integration(
        entry_id=hub.entry_id, include_health=True
    )

    repairs = read["health"]["repairs"]
    assert [issue["issue_id"] for issue in repairs["issues"]] == ["relay_broken"]
    assert repairs["status"] == read["health"]["status"] == "error"


@pytest.mark.usefixtures("fresh_card_state")
async def test_concurrent_health_reads_all_get_rated(
    component_core_client: HomeAssistantClient,
    flow_tools: IntegrationTools,
    hub: MockConfigEntry,
) -> None:
    """Reads at the same time share the frontend engine; none of them may
    lock it for the others."""
    tools = IntegrationTools(component_core_client)

    reads = await asyncio.gather(
        *(
            tools.ha_get_integration(entry_id=hub.entry_id, include_health=True)
            for _ in range(4)
        )
    )

    assert all("health" in read for read in reads)


@pytest.mark.parametrize("flow_client", ["without_component"], indirect=True)
async def test_include_health_without_the_component_says_it_is_needed(
    flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    read = await flow_tools.ha_get_integration(
        entry_id=hub.entry_id, include_health=True
    )

    assert "health" not in read
    assert NEEDS_COMPONENT in read["warnings"]


async def test_include_flows_lists_the_discovered_devices_of_the_domain(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    flow_id = await start_discovery(hass)

    listed = await flow_tools.ha_get_integration(include_flows=True, domain=STEPS)
    other = await flow_tools.ha_get_integration(include_flows=True, domain=MENU)

    (flow,) = listed["flows_in_progress"]
    assert (flow["flow_id"], flow["context"]["source"]) == (
        flow_id,
        "integration_discovery",
    )
    assert other["flows_in_progress"] == []


async def test_ignoring_a_discovered_flow_returns_the_entry_core_stored(
    hass: HomeAssistant, flow_client: HomeAssistantClient, flow_tools: IntegrationTools
) -> None:
    """Core answers an ignore with nothing; the entry it stored is read back
    and returned as Core lists it."""
    flow_id = await start_discovery(hass)

    result = await flow_tools.ha_set_integration(
        domain=STEPS, flow_id=flow_id, ignore=DISCOVERED
    )

    assert config_flow_ids(hass) == []
    (ignored,) = hass.config_entries.async_entries(STEPS, include_ignore=True)
    assert (ignored.source, ignored.title) == (SOURCE_IGNORE, DISCOVERED)
    listed = await flow_client.run_ws_command(
        {"type": "config_entries/get", "domain": STEPS}
    )
    assert result["entries"] == listed


async def test_an_ignore_whose_entry_read_before_is_lost_ignores_nothing(
    hass: HomeAssistant, flow_client: HomeAssistantClient, flow_tools: IntegrationTools
) -> None:
    """The entries are read before the ignore to tell the new one apart; when
    that read gets no answer the flow is left as it is."""
    flow_id = await start_discovery(hass)
    socket = await pooled_socket(flow_client)

    with dropped_on(hass, "config_entries/get", socket):
        body = await rejected_call_body(
            flow_tools.ha_set_integration(
                domain=STEPS, flow_id=flow_id, ignore=DISCOVERED
            )
        )

    assert "Nothing was ignored" in body["error"]["message"]
    assert config_flow_ids(hass) == [flow_id]
    assert hass.config_entries.async_entries(STEPS, include_ignore=True) == []


async def test_an_ignore_returns_only_the_entry_it_stored(
    hass: HomeAssistant, flow_client: HomeAssistantClient, flow_tools: IntegrationTools
) -> None:
    """An entry the domain already had is not in the result: only the
    ignore entry Core stored is."""
    MockConfigEntry(domain=STEPS, title="Kept", unique_id="kept").add_to_hass(hass)
    flow_id = await start_discovery(hass)

    result = await flow_tools.ha_set_integration(
        domain=STEPS, flow_id=flow_id, ignore=DISCOVERED
    )

    assert [row["title"] for row in result["entries"]] == [DISCOVERED]
    assert [row["source"] for row in result["entries"]] == [SOURCE_IGNORE]


async def test_an_ignore_whose_entry_read_back_is_lost_says_the_ignore_ran(
    hass: HomeAssistant, flow_client: HomeAssistantClient, flow_tools: IntegrationTools
) -> None:
    """The ignore is done when the read-back loses its connection: the reply
    says it was ignored and that the entries were not read, never an error
    that invites ignoring it again."""
    flow_id = await start_discovery(hass)
    socket = await pooled_socket(flow_client)

    with dropped_on(hass, "config_entries/get", socket, after=1):
        result = await flow_tools.ha_set_integration(
            domain=STEPS, flow_id=flow_id, ignore=DISCOVERED
        )

    assert result["success"] is True
    assert "entries" not in result
    assert any("not read back" in warning for warning in result["warnings"])
    (ignored,) = hass.config_entries.async_entries(STEPS, include_ignore=True)
    assert ignored.source == SOURCE_IGNORE


@pytest.mark.parametrize("named", ["gone", "other_domain"])
async def test_ignore_of_a_flow_core_does_not_list_for_the_domain_ignores_nothing(
    hass: HomeAssistant, flow_tools: IntegrationTools, named: str
) -> None:
    flow_id = await start_discovery(hass)
    call = (
        {"domain": STEPS, "flow_id": "gone"}
        if named == "gone"
        else {"domain": MENU, "flow_id": flow_id}
    )

    body = await rejected_call_body(flow_tools.ha_set_integration(**call, ignore="x"))

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert config_flow_ids(hass) == [flow_id]
    assert hass.config_entries.async_entries(STEPS, include_ignore=True) == []


async def test_ignore_with_an_empty_title_is_refused_not_answered(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    """An empty ignore must not fall through to continuing the flow."""
    flow_id = await start_discovery(hass)

    body = await rejected_call_body(
        flow_tools.ha_set_integration(domain=STEPS, flow_id=flow_id, ignore="")
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert config_flow_ids(hass) == [flow_id]
    assert hass.config_entries.async_entries(STEPS, include_ignore=True) == []


async def test_ignore_refuses_a_reauth_flow_and_keeps_the_entry(
    hass: HomeAssistant, flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    """Core would store the ignore entry under the hub's own unique_id and
    remove the hub."""
    flow_id = await start_reauth(hass, hub)

    body = await rejected_call_body(
        flow_tools.ha_set_integration(domain=STEPS, flow_id=flow_id, ignore="x")
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert config_flow_ids(hass) == [flow_id]
    assert hass.config_entries.async_entries(STEPS) == [hub]


@pytest.mark.parametrize(
    "call",
    [
        {"domain": STEPS, "flow_id": "f", "ignore": "x", "config": {"a": 1}},
        {"domain": STEPS, "ignore": "x"},
        {"entry_id": "e", "entry_settings": {"title": "x"}, "domain": STEPS},
        {"entry_id": "e", "entry_settings": {"title": "x"}, "enabled": False},
    ],
    ids=[
        "ignore-with-config",
        "ignore-without-flow",
        "settings-with-domain",
        "settings-with-enabled",
    ],
)
async def test_a_mode_mixed_with_another_is_refused(
    flow_tools: IntegrationTools, call: dict[str, Any]
) -> None:
    body = await rejected_call_body(flow_tools.ha_set_integration(**call))

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"


async def test_entry_settings_rename_the_entry_and_set_its_system_options(
    flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    result = await flow_tools.ha_set_integration(
        entry_id=hub.entry_id,
        entry_settings={"title": "Garage", "pref_disable_polling": True},
    )

    assert (hub.title, hub.pref_disable_polling) == ("Garage", True)
    assert result["entry"]["title"] == "Garage"


async def test_entry_settings_with_an_empty_ignore_is_refused(
    flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    body = await rejected_call_body(
        flow_tools.ha_set_integration(
            entry_id=hub.entry_id, entry_settings={"title": "Garage"}, ignore=""
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert hub.title == "Hub"


@pytest.mark.parametrize(
    ("command", "context", "read_back"),
    [
        (
            "config_entries/update",
            {"entry_id": "e"},
            "ha_get_integration(entry_id=...)",
        ),
        (
            "config_entries/subentries/update",
            {"entry_id": "e", "subentry_id": "s"},
            "include_subentries=True",
        ),
    ],
    ids=["entry", "subentry"],
)
async def test_a_settings_write_whose_answer_is_lost_may_have_applied(
    flow_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    context: dict[str, str],
    read_back: str,
) -> None:
    monkeypatch.setattr(
        flow_client,
        "run_ws_command",
        AsyncMock(side_effect=HomeAssistantCommandTimeout("no answer")),
    )

    body = await rejected_call_body(
        send_settings_write(flow_client, {"type": command}, context)
    )

    assert body["status"] == "applied_but_unverified"
    assert read_back in str(body["error"])


async def test_a_settings_write_that_never_left_is_not_reported_as_applied(
    flow_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a command that never left can be retried as it is."""
    monkeypatch.setattr(
        flow_client,
        "run_ws_command",
        AsyncMock(side_effect=HomeAssistantCommandNotSent("no socket")),
    )

    with pytest.raises(HomeAssistantCommandNotSent):
        await send_settings_write(
            flow_client, {"type": "config_entries/update"}, {"entry_id": "e"}
        )


async def test_a_subentry_rename_whose_read_back_fails_still_reports_the_rename(
    hass: HomeAssistant,
    flow_tools: IntegrationTools,
    flow_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = _winged_entry(hass)
    monkeypatch.setattr(
        flow_client,
        "list_config_subentries",
        AsyncMock(side_effect=HomeAssistantConnectionError("closed")),
    )

    result = await flow_tools.ha_set_integration(
        entry_id=entry.entry_id, subentry_id="wing", entry_settings={"title": "East"}
    )

    assert entry.subentries["wing"].title == "East"
    assert result["success"] is True
    assert result["warnings"] == [
        "Could not read the subentry back after its update: closed"
    ]


async def test_a_refused_subentry_read_back_keeps_the_saved_rename(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    entry = _winged_entry(hass)

    with registry_lookup_failing(hass, "config_entries/subentries/list"):
        result = await flow_tools.ha_set_integration(
            entry_id=entry.entry_id,
            subentry_id="wing",
            entry_settings={"title": "East"},
        )

    assert entry.subentries["wing"].title == "East"
    assert result["subentry"] is None
    [warning] = result["warnings"]
    assert "the subentry back after its update" in warning


async def test_a_subentry_gone_before_the_read_back_is_shown_as_none(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    entry = _winged_entry(hass)

    def remove(msg: dict[str, Any]) -> None:
        hass.config_entries.async_remove_subentry(entry, "wing")

    with before_handling(hass, "config_entries/subentries/list", remove):
        result = await flow_tools.ha_set_integration(
            entry_id=entry.entry_id,
            subentry_id="wing",
            entry_settings={"title": "East"},
        )

    assert result["subentry"] is None


async def test_an_entry_setting_core_does_not_take_reaches_core_and_is_refused(
    flow_tools: IntegrationTools, hub: MockConfigEntry
) -> None:
    """Keys go to Core as given, so Core's own schema decides and its refusal
    comes back as the tool's."""
    body = await rejected_call_body(
        flow_tools.ha_set_integration(
            entry_id=hub.entry_id, entry_settings={"title": "X", "colour": "red"}
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert hub.title == "Hub"


@pytest.mark.parametrize("field", ["id", "_wait_timeout"])
@pytest.mark.parametrize("target", ["entry", "subentry"])
async def test_entry_settings_cannot_set_the_websocket_envelope(
    flow_tools: IntegrationTools, hub: MockConfigEntry, field: str, target: str
) -> None:
    """A message id of the caller's would be one Core never answers, and Core
    would refuse every later command on the shared connection."""
    extra = {"subentry_id": "s1"} if target == "subentry" else {}

    body = await rejected_call_body(
        flow_tools.ha_set_integration(
            entry_id=hub.entry_id, entry_settings={"title": "X", field: 10**9}, **extra
        )
    )

    assert body["error"]["code"] == "VALIDATION_FAILED"
    assert hub.title == "Hub"


def _winged_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=STEPS,
        subentries_data=[
            ConfigSubentryDataWithId(
                data={},
                subentry_id="wing",
                subentry_type="wing",
                title="Wing",
                unique_id=None,
            )
        ],
    )
    entry.add_to_hass(hass)
    return entry


async def test_entry_settings_with_subentry_id_rename_the_subentry(
    hass: HomeAssistant, flow_tools: IntegrationTools
) -> None:
    entry = _winged_entry(hass)

    result = await flow_tools.ha_set_integration(
        entry_id=entry.entry_id, subentry_id="wing", entry_settings={"title": "East"}
    )

    assert entry.subentries["wing"].title == "East"
    assert result["subentry"]["title"] == "East"


async def test_config_set_helper_name_renames_a_subentry_without_a_flow(
    hass: HomeAssistant, flow_tools: IntegrationTools, flow_client: HomeAssistantClient
) -> None:
    entry = _winged_entry(hass)

    result = await HelperConfigTools(flow_client).ha_config_set_helper(
        helper_type="config_subentry",
        entry_id=entry.entry_id,
        subentry_id="wing",
        name="East",
    )

    assert entry.subentries["wing"].title == "East"
    assert result["operation"] == "renamed"
    assert config_flow_ids(hass) == []


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"subentry_id": "wing", "config": {"a": 1}},
        {"subentry_id": "wing", "action": "create"},
    ],
    ids=["create", "with-config", "action-create"],
)
async def test_config_set_helper_name_on_anything_but_a_rename_is_refused(
    hass: HomeAssistant,
    flow_tools: IntegrationTools,
    flow_client: HomeAssistantClient,
    extra: dict[str, Any],
) -> None:
    """name was not used for config_subentry before; now it only renames, so
    a create or a reconfigure carrying it is refused rather than half done."""
    entry = _winged_entry(hass)

    body = await rejected_call_body(
        HelperConfigTools(flow_client).ha_config_set_helper(
            helper_type="config_subentry",
            entry_id=entry.entry_id,
            subentry_type="wing",
            name="East",
            **extra,
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert entry.subentries["wing"].title == "Wing"


@pytest.mark.usefixtures("fresh_card_state")
async def test_system_health_lists_the_flows_and_the_entries_needing_attention(
    hass: HomeAssistant,
    flow_tools: IntegrationTools,
    component_core_client: HomeAssistantClient,
    hub: MockConfigEntry,
) -> None:
    reauth = await start_reauth(hass, hub)
    discovered = await start_discovery(hass)

    health = await SystemTools(component_core_client).ha_get_system_health(
        include=["config_flows", "config_entry_health"]
    )

    flows = {flow["flow_id"] for flow in health["config_flows"]["flows"]}
    assert flows == {reauth, discovered}
    rated = {
        e["entry_id"]: e["health"] for e in health["config_entry_health"]["entries"]
    }
    assert rated[hub.entry_id]["status"] == "error"
