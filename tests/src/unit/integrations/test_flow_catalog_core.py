"""What Home Assistant can create, as ha_config_list_helpers(catalog=True) and
ha_get_integration(catalog=True) list it (#3217).

Every row is Core's: the server's client talks to a real ``hass``. The helper
types are Core's ``integration/descriptions``, custom integrations included;
the integrations are what Core's own ``config__search_integrations`` answers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import probatio
import pytest
from homeassistant.auth.models import User
from homeassistant.components import websocket_api
from homeassistant.components.frontend import websocket_get_translations
from homeassistant.components.websocket_api import commands as core_ws_commands
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.loader import async_get_integration_descriptions
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools import websocket_api as component_ws_api
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._core_setup import install_custom_helper, with_config_component
from .._routing_core import held_command
from .._tool_errors import rejected_call_body


@pytest.fixture
async def helpers(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> HelperConfigTools:
    websocket_api.async_register_command(hass, websocket_get_translations)
    return HelperConfigTools(await with_config_component(hass, core_client))


@pytest.fixture
async def integrations(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> IntegrationTools:
    """With the component; ``llm`` serves Core's own search."""
    assert await async_setup_component(hass, "llm", {})
    client = await with_config_component(hass, core_client)
    component_ws_api.async_register_commands(hass)
    return IntegrationTools(client)


async def _cores_search(
    hass: HomeAssistant, user: User, search: dict[str, Any]
) -> dict[str, Any]:
    """Core's own answer to ``search``; raises what Core raises."""
    api = await llm.async_get_api(
        hass,
        llm.LLM_API_HOME_ASSISTANT,
        llm.LLMContext(
            platform="test",
            context=Context(user_id=user.id),
            language=hass.config.language,
            assistant="conversation",
            device_id=None,
        ),
    )
    result = await api.async_call_tool(
        llm.ToolInput(tool_name="config__search_integrations", tool_args=search)
    )
    assert not result.error, result.data
    return dict(result.data)


# --- helper types ----------------------------------------------------------------


async def test_the_helper_catalog_lists_what_core_can_create(
    hass: HomeAssistant,
    helpers: HelperConfigTools,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enable_custom_integrations: None,
) -> None:
    """Every helper type Core's Create helper catalog offers, a custom one
    included, with its categories as Core sends them."""
    install_custom_helper(tmp_path, monkeypatch, "catalog_probe_helper")

    rows = {
        row["helper_type"]: row
        for row in (await helpers.ha_config_list_helpers("all", catalog=True))[
            "catalog"
        ]
    }

    core = (await async_get_integration_descriptions(hass))["core"]["helper"]
    assert "catalog_probe_helper" in rows
    assert rows["derivative"]["categories"] == core["derivative"]["categories"]
    assert rows["derivative"]["config_flow"] is True
    assert rows["counter"]["config_flow"] is False
    # A helper Core offers without a flow, which ha_config_set_helper cannot create.
    assert "manual" in core
    assert "manual" not in rows


async def test_a_custom_helper_replaces_cores_of_the_same_domain(
    helpers: HelperConfigTools,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enable_custom_integrations: None,
) -> None:
    """Core runs the custom integration, so its row is the one listed."""
    install_custom_helper(tmp_path, monkeypatch, "threshold")

    listed = await helpers.ha_config_list_helpers("threshold", catalog=True)

    assert [(r["helper_type"], r["name"]) for r in listed["catalog"]] == [
        ("threshold", "My Helper")
    ]


async def test_a_category_keeps_its_subcategories_and_a_subcategory_only_itself(
    hass: HomeAssistant, helpers: HelperConfigTools
) -> None:
    store = await helpers.ha_config_list_helpers(
        "all", catalog=True, category="helpers.store_value"
    )
    every = await helpers.ha_config_list_helpers(
        "all", catalog=True, category="helpers"
    )

    assert store["catalog"]
    for row in store["catalog"]:
        assert "helpers.store_value" in row["categories"]
    assert {r["helper_type"] for r in store["catalog"]} < {
        r["helper_type"] for r in every["catalog"]
    }
    for row in every["catalog"]:
        assert any(c.partition(".")[0] == "helpers" for c in row["categories"])


async def test_a_storage_type_outside_the_dialog_is_marked_a_storage_helper(
    hass: HomeAssistant, helpers: HelperConfigTools
) -> None:
    """A person is created with ha_config_set_helper, though Core's Create
    helper catalog does not list it: the empty answer marks it a storage
    helper."""
    listed = (await async_get_integration_descriptions(hass))["core"]["helper"]
    assert "person" not in listed

    result = await helpers.ha_config_list_helpers("person", catalog=True)

    assert result["catalog"] == []
    assert result["storage_helper"] is True
    assert "warnings" not in result


async def test_an_unknown_category_lists_the_categories_there_are(
    helpers: HelperConfigTools,
) -> None:
    result = await helpers.ha_config_list_helpers(
        "all", catalog=True, category="no_such_category"
    )

    assert result["catalog"] == []
    assert "helpers" in result["warnings"][0]


async def test_a_known_category_is_not_called_unknown_when_the_type_empties_it(
    helpers: HelperConfigTools,
) -> None:
    result = await helpers.ha_config_list_helpers(
        "counter", catalog=True, category="helpers.calculate_value"
    )

    assert result["catalog"] == []
    assert not any("No entry has category" in w for w in result.get("warnings", []))


async def test_a_catalog_core_refuses_comes_back_with_cores_code(
    helpers: HelperConfigTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*args: Any, **kwargs: Any) -> Any:
        raise HomeAssistantError("descriptions unavailable")

    monkeypatch.setattr(core_ws_commands, "async_get_integration_descriptions", fail)

    body = await rejected_call_body(helpers.ha_config_list_helpers("all", catalog=True))

    assert body["ha_error_code"] == "home_assistant_error"
    assert "descriptions unavailable" in body["error"]["message"]


# --- integrations ----------------------------------------------------------------


@pytest.mark.parametrize(
    "search",
    [
        {"query": "google"},
        {"query": "energy", "category": "helpers"},
        {"category": "helpers", "offset": 3},
        {"query": "no integration is called this"},
    ],
    ids=["query", "query_and_category", "category_and_offset", "nothing_found"],
)
async def test_the_integration_catalog_is_cores_own_search(
    hass: HomeAssistant,
    hass_admin_user: User,
    integrations: IntegrationTools,
    search: dict[str, Any],
) -> None:
    core = await _cores_search(hass, hass_admin_user, search)

    found = await integrations.ha_get_integration(catalog=True, **search)

    assert found == {"success": True, **core}


async def test_the_next_page_starts_at_the_offset_core_names(
    hass: HomeAssistant, hass_admin_user: User, integrations: IntegrationTools
) -> None:
    first = await integrations.ha_get_integration(catalog=True, query="a")
    search = {"query": "a", "offset": first["next_offset"]}

    second = await integrations.ha_get_integration(catalog=True, **search)

    core = await _cores_search(hass, hass_admin_user, search)
    assert second["result"] == core["result"]
    assert second["result"][0] not in first["result"]


@pytest.mark.parametrize(
    "search",
    [{}, {"query": "hue", "category": "no_such_category"}],
    ids=["neither_query_nor_category", "unknown_category"],
)
async def test_a_search_core_refuses_comes_back_with_cores_reason(
    hass: HomeAssistant,
    hass_admin_user: User,
    integrations: IntegrationTools,
    search: dict[str, Any],
) -> None:
    with pytest.raises((HomeAssistantError, probatio.Invalid)) as refused:
        await _cores_search(hass, hass_admin_user, search)

    body = await rejected_call_body(
        integrations.ha_get_integration(catalog=True, **search)
    )

    assert str(refused.value)
    assert body["error"]["message"] == str(refused.value)
    assert body["error"]["code"] == "VALIDATION_FAILED"
    assert body["core_error"] == {
        "error": type(refused.value).__name__,
        "error_text": str(refused.value),
    }


async def test_the_integration_catalog_needs_the_component(
    core_client: HomeAssistantClient,
) -> None:
    body = await rejected_call_body(
        IntegrationTools(core_client).ha_get_integration(catalog=True, query="hue")
    )

    assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert "ha_mcp_tools custom component, which is missing" in body["error"]["message"]


@pytest.mark.legacy_component_fallback
async def test_a_search_the_component_does_not_answer_is_no_missing_component(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    integrations: IntegrationTools,
) -> None:
    async with held_command(hass, core_client, "ha_mcp_tools/integration_search"):
        body = await rejected_call_body(
            integrations.ha_get_integration(catalog=True, query="hue")
        )

    assert body["error"]["code"] == "COMPONENT_COMMAND_FAILED"
    assert "missing" not in body["error"]["message"]


# --- parameters --------------------------------------------------------------------


async def test_a_category_without_catalog_is_refused_by_both_tools(
    helpers: HelperConfigTools, integrations: IntegrationTools
) -> None:
    for call in (
        helpers.ha_config_list_helpers("all", category="helpers"),
        integrations.ha_get_integration(category="energy"),
    ):
        body = await rejected_call_body(call)
        assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"


async def test_entry_parameters_beside_catalog_are_named_as_ignored(
    helpers: HelperConfigTools, integrations: IntegrationTools
) -> None:
    helper = await helpers.ha_config_list_helpers(
        "derivative", catalog=True, describe=True, limit=10, offset=5
    )
    integration = await integrations.ha_get_integration(
        catalog=True, query="met", domain="met", include_options=True, limit=1
    )

    (helper_warning,) = helper["warnings"]
    for name in ("describe", "limit", "offset"):
        assert name in helper_warning
    (warning,) = integration["warnings"]
    for name in ("domain", "include_options", "limit"):
        assert name in warning
