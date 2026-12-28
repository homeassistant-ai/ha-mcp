"""The dashboard settings Home Assistant keeps beside a dashboard's config.

Core's own ``lovelace`` and ``frontend`` answer every call: the dashboard rows,
the panels (the built-in Overview is the ``home`` panel), and the frontend
system data that holds the default dashboard and the Overview's preferences.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.websocket_api import ERR_INVALID_FORMAT
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_dashboards import DashboardConfigTools

from .._assist_pipeline_core import core_result as _result
from .._client_spies import sent_messages
from .._command_faults import registry_lookup_failing
from .._entity_registry_core import sent_types
from .._tool_errors import rejected_call_body

_VIEWS = {"views": [{"title": "Mine"}]}


@pytest.fixture(autouse=True)
async def core(
    request: pytest.FixtureRequest, hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Core with its dashboards and its frontend, as every UI install has. A
    test's parameter is a config an earlier run left in the old default slot,
    which Core's start turns into a ``lovelace`` dashboard."""
    if stored := getattr(request, "param", None):
        hass_storage["lovelace"] = {
            "version": 1,
            "minor_version": 1,
            "key": "lovelace",
            "data": {"config": stored},
        }
    assert await async_setup_component(hass, "frontend", {})
    assert await async_setup_component(hass, "lovelace", {})


@pytest.fixture
def tools(core_client: HomeAssistantClient) -> DashboardConfigTools:
    return DashboardConfigTools(core_client)


async def _system_data(client: HomeAssistantClient, key: str) -> Any:
    return (await _result(client, type="frontend/get_system_data", key=key))["value"]


async def test_a_single_word_path_is_created_when_core_is_told_to_allow_it(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """Core takes a url_path without a hyphen when the create allows a single
    word; the tool had no way to say so. The reply carries Core's row."""
    result = await tools.ha_config_set_dashboard(
        url_path="kitchen", title="Kitchen", allow_single_word=True
    )

    rows = await _result(core_client, type="lovelace/dashboards/list")
    [row] = [row for row in rows if row["url_path"] == "kitchen"]
    assert result["dashboard"] == row
    assert result["dashboard_id"] == row["id"]


async def test_cores_hyphen_refusal_names_its_own_switch(
    tools: DashboardConfigTools,
) -> None:
    body = await rejected_call_body(
        tools.ha_config_set_dashboard(url_path="kitchen", title="Kitchen")
    )

    assert body["error"]["message"].startswith("Url path needs to contain a hyphen (-)")
    assert any(
        "allow_single_word=True" in hint for hint in body["error"]["suggestions"]
    )
    assert body["ha_error_code"] == ERR_INVALID_FORMAT


async def test_a_built_in_dashboards_sidebar_settings_are_its_panel_settings(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """The built-in Overview has no dashboard row, so the tool tried to create
    it; its sidebar title is a panel setting, as its own dialog saves it."""
    with sent_messages(core_client) as spy:
        result = await tools.ha_config_set_dashboard(url_path="home", title="Start")

    # Nor is a dashboard config read back, which a panel does not have.
    assert not {"lovelace/dashboards/create", "lovelace/config"} & set(sent_types(spy))
    assert (result["action"], result["metadata_updated"]) == ("update", True)
    assert "warnings" not in result
    panels = await _result(core_client, type="get_panels")
    assert panels["home"]["title"] == "Start"


async def test_set_default_keeps_the_rest_of_cores_frontend_settings(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """ "Set as default" writes one field of the ``core`` system data; the
    fields beside it stay."""
    await _result(
        core_client,
        type="frontend/set_system_data",
        key="core",
        value={"onboarded_version": "2026.12.3"},
    )

    result = await tools.ha_config_set_dashboard(
        url_path="my-dash", title="Mine", set_default=True
    )

    assert result["default_panel"] == "my-dash"
    assert await _system_data(core_client, "core") == {
        "onboarded_version": "2026.12.3",
        "default_panel": "my-dash",
    }
    listing = await tools.ha_config_get_dashboard(list_only=True)
    assert listing["default_panel"] == "my-dash"


async def test_set_default_alone_is_a_change(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    await tools.ha_config_set_dashboard(url_path="my-dash", title="Mine")

    result = await tools.ha_config_set_dashboard(url_path="my-dash", set_default=True)

    assert result["default_panel"] == "my-dash"


async def test_the_overviews_preferences_are_saved_and_read_whole(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """The built-in Overview has no config, only the preferences its editor
    saves; neither tool reached them."""
    preferences = {"hide_welcome_message": True, "favorite_entities": ["light.hall"]}

    saved = await tools.ha_config_set_dashboard(
        url_path="home", overview_preferences=preferences
    )

    assert saved["overview_preferences"] == preferences
    assert await _system_data(core_client, "home") == preferences
    read = await tools.ha_config_get_dashboard(url_path="home")
    assert read["overview_preferences"] == preferences


async def test_the_overviews_settings_are_applied_together(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """A sidebar setting sent with the preferences was dropped without a word.
    ``previous`` holds what the call replaced, which no edit backup does."""
    await _result(
        core_client,
        type="frontend/set_system_data",
        key="home",
        value={"favorite_entities": ["light.hall"]},
    )

    result = await tools.ha_config_set_dashboard(
        url_path="home",
        overview_preferences={"hide_welcome_message": True},
        title="Start",
        set_default=True,
    )

    panels = await _result(core_client, type="get_panels")
    assert panels["home"]["title"] == "Start"
    assert await _system_data(core_client, "home") == {"hide_welcome_message": True}
    assert (await _system_data(core_client, "core"))["default_panel"] == "home"
    previous = result["previous"]
    assert previous["overview_preferences"] == {"favorite_entities": ["light.hall"]}
    assert previous["default_panel"] is None
    assert previous["panel"]["title"] != "Start"


async def test_a_default_that_cannot_be_set_does_not_hide_the_saved_dashboard(
    hass: HomeAssistant, core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """Reported as a failure of the call, the dashboard would be made again."""
    with registry_lookup_failing(hass, "frontend/get_system_data"):
        result = await tools.ha_config_set_dashboard(
            url_path="my-dash", title="Mine", config=_VIEWS, set_default=True
        )

    assert (result["dashboard_created"], result["config_updated"]) == (True, True)
    assert "default_panel" not in result
    assert any("frontend settings" in warning for warning in result["warnings"])


async def test_a_default_that_cannot_be_set_alone_is_an_error(
    hass: HomeAssistant, core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    await tools.ha_config_set_dashboard(url_path="my-dash", title="Mine")

    with registry_lookup_failing(hass, "frontend/get_system_data"):
        body = await rejected_call_body(
            tools.ha_config_set_dashboard(url_path="my-dash", set_default=True)
        )

    assert "frontend settings" in body["error"]["message"]


async def test_a_config_for_a_built_in_dashboard_changes_nothing(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """Its title was changed before the config was refused."""
    before = (await _result(core_client, type="get_panels"))["climate"]

    await rejected_call_body(
        tools.ha_config_set_dashboard(
            url_path="climate", title="Heat", config=_VIEWS, force_replace=True
        )
    )

    assert (await _result(core_client, type="get_panels"))["climate"] == before


async def test_a_screenshot_or_view_asked_of_the_overview_is_not_dropped(
    tools: DashboardConfigTools,
) -> None:
    read = await tools.ha_config_get_dashboard(url_path="home", include_screenshot=True)
    refused = await rejected_call_body(
        tools.ha_config_get_dashboard(url_path="home", view_path="lights")
    )

    # The screenshot feature is off in this installation, which it says.
    assert any("creenshot" in warning for warning in read["warnings"])
    assert refused["error"]["code"] == "VALIDATION_INVALID_PARAMETER"


@pytest.mark.parametrize(
    "arguments",
    [{"url_path": "my-dash"}, {"url_path": "home", "config": _VIEWS}],
    ids=["another dashboard", "with a config"],
)
async def test_overview_preferences_go_with_no_config(
    core_client: HomeAssistantClient,
    tools: DashboardConfigTools,
    arguments: dict[str, Any],
) -> None:
    body = await rejected_call_body(
        tools.ha_config_set_dashboard(
            overview_preferences={"hide_welcome_message": True}, **arguments
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert await _system_data(core_client, "home") is None


async def test_a_config_for_the_old_default_slot_is_refused_beside_the_overview(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """Core accepts a config for its old default slot, and nothing shows it
    until a restart turns it into a dashboard of its own: the write is refused
    and nothing is stored."""
    with sent_messages(core_client) as spy:
        body = await rejected_call_body(
            tools.ha_config_set_dashboard(url_path="default", config=_VIEWS)
        )

    assert "built-in Overview" in body["error"]["message"]
    assert "lovelace/config/save" not in sent_types(spy)


async def test_a_config_left_in_the_old_default_slot_can_be_deleted(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """Core lists no dashboard for it, so its delete answered "not found"."""
    await _result(core_client, type="lovelace/config/save", config=_VIEWS)

    result = await tools.ha_config_delete_dashboard(url_path="default")

    assert result["success"] is True
    body = await rejected_call_body(tools.ha_config_delete_dashboard("default"))
    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"


async def test_an_old_default_config_core_cannot_read_is_not_reported_missing(
    hass: HomeAssistant, core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    await _result(core_client, type="lovelace/config/save", config=_VIEWS)

    with (
        registry_lookup_failing(hass, "lovelace/config"),
        sent_messages(core_client) as sent,
    ):
        body = await rejected_call_body(tools.ha_config_delete_dashboard("default"))

    assert "registry unavailable" in body["error"]["message"]
    assert body["error"]["code"] != "RESOURCE_NOT_FOUND"
    assert not [t for t in sent_types(sent) if t.endswith("/delete")]


@pytest.mark.parametrize("core", [{"views": [{"title": "Earlier"}]}], indirect=True)
async def test_a_lovelace_dashboard_core_lists_is_written(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    """Core's start turns a config stored in the old default slot into a
    ``lovelace`` dashboard it lists; that one is an ordinary dashboard."""
    rows = await _result(core_client, type="lovelace/dashboards/list")
    assert "lovelace" in [row["url_path"] for row in rows]

    result = await tools.ha_config_set_dashboard(
        url_path="lovelace", config=_VIEWS, force_replace=True
    )

    assert result["config_updated"] is True


async def test_set_default_with_a_transform_is_refused_not_dropped(
    core_client: HomeAssistantClient, tools: DashboardConfigTools
) -> None:
    await tools.ha_config_set_dashboard(url_path="my-dash", title="Mine", config=_VIEWS)

    body = await rejected_call_body(
        tools.ha_config_set_dashboard(
            url_path="my-dash",
            python_transform="config['views'][0]['title'] = 'Changed'",
            config_hash="0" * 8,
            set_default=True,
        )
    )

    assert "python_transform cannot be combined" in body["error"]["message"]
    assert await _system_data(core_client, "core") is None
