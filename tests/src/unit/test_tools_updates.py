"""``ha_manage_updates`` on a real ``hass``: list, get, refresh and the release
channel; the batch actions are in ``test_tools_updates_batch``.

Updates are entities of Core's ``update`` integration (``_tools_updates_core``);
what the tool reads from GitHub, the Home Assistant blog and PyPI is served by
respx.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohasupervisor.models import UpdateChannel
from homeassistant.components.hassio.entity import (
    HassioAddonEntity,
    HassioCoreEntity,
    HassioOSEntity,
    HassioSupervisorEntity,
)
from homeassistant.components.update import UpdateDeviceClass, UpdateEntityFeature
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_capture_events, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from ha_mcp import update_check
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantCommandError

from ._card_definitions_core import CardIndex
from ._card_definitions_core import card_index as card_index
from ._card_definitions_core import fresh_card_state as fresh_card_state
from ._command_faults import before_handling
from ._hacs_marketplace import set_up_marketplace, stored
from ._hassio_updates_core import (
    OTHER_APP,
    OTHER_SLUG,
    hassio_entity,
    offer_core_update,
)
from ._hassio_updates_core import core_versions as core_versions
from ._hassio_updates_core import hassio_updates as hassio_updates
from ._tool_errors import error_body, error_of
from ._tools_addons_core import Route, Supervisor, app_info, timers
from ._tools_addons_core import app_route as app_route
from ._tools_addons_core import core_supervisor as core_supervisor
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app
from ._tools_updates_core import (
    SoftwareUpdate,
    Web,
    manage_updates,
    page_text,
    restore_update,
    set_up_updates,
    supervisor_info,
)
from ._tools_updates_core import either_client as either_client
from ._tools_updates_core import web as web

# With the component, the tool runs the installed frontend's own code.
pytestmark = pytest.mark.usefixtures("fresh_card_state")

INSTALL = UpdateEntityFeature.INSTALL
RELEASE_URL = "https://github.com/owner/repo/releases/tag/v1.0.0"


@pytest.fixture(autouse=True)
def no_self_update_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's own PyPI check stays off unless a test turns it on."""
    monkeypatch.setenv(update_check.DISABLE_ENV, "1")


async def listed(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    update: SoftwareUpdate,
    integration: str = "test",
) -> dict[str, Any]:
    """The one listed update, as ``list`` reports it."""
    await set_up_updates(hass, update, integration=integration)
    result = await manage_updates(client)
    [entry] = result["updates"]
    return dict(entry)


class TestServerOwnUpdate:
    """``list`` also tells whether a newer ha-mcp is out."""

    async def test_newer_server_release_is_reported(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        web: Web,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for name in (update_check.DISABLE_ENV, "SUPERVISOR_TOKEN", "HA_MCP_EMBEDDED"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HA_MCP_BUILD_VERSION", "7.8.0")
        web.serve(
            "https://pypi.org/pypi/ha-mcp/json", json={"info": {"version": "7.9.0"}}
        )
        await set_up_updates(hass)

        result = await manage_updates(core_client)

        assert result["ha_mcp_update"] == {
            "current": "7.8.0",
            "latest": "7.9.0",
            "update_available": True,
        }

    async def test_no_server_update_field_when_the_check_is_off(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await set_up_updates(hass)

        result = await manage_updates(core_client)

        assert "ha_mcp_update" not in result


class TestServerOwnApp:
    """Installing the app this server runs in restarts the server, so the call
    that installs it never gets its answer."""

    async def test_in_the_app_list_marks_the_server_app_and_warns(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        app_route: Route,
        component_core_client: HomeAssistantClient,
    ) -> None:
        hassio_updates.answer(
            "GET", "/addons/self/info", app_info(OTHER_SLUG, name=OTHER_APP)
        )
        own = hassio_entity(hass, HassioAddonEntity, OTHER_APP).entity_id

        result = await manage_updates(component_core_client)

        marked = {u["entity_id"]: u.get("runs_this_server") for u in result["updates"]}
        assert [eid for eid, mark in marked.items() if mark] == [own]
        [warning] = result["warnings"]
        assert own in warning

    async def test_outside_the_app_nothing_is_marked_and_supervisor_is_not_asked(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_core_client: HomeAssistantClient,
    ) -> None:
        result = await manage_updates(component_core_client)

        assert not any("runs_this_server" in u for u in result["updates"])
        assert "warnings" not in result
        assert ("GET", "/addons/self/info") not in hassio_updates.requests

    async def test_an_unreadable_app_identity_marks_nothing_and_warns_nothing(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        app_route: Route,
        component_core_client: HomeAssistantClient,
    ) -> None:
        app_route.supervisor.refuse("GET", "/addons/self/info", "Unknown app")

        result = await manage_updates(component_core_client)

        assert not any("runs_this_server" in u for u in result["updates"])
        assert "warnings" not in result
        assert ("GET", "/addons/self/info") in app_route.supervisor.requests


class TestCategories:
    """Without the component, each update carries a category read from the
    integration that owns it and Core's attributes, never from its entity_id;
    with it, which of Supervisor's updates it is comes from Core's entity."""

    @pytest.mark.parametrize(
        ("integration", "title", "device_class", "category"),
        [
            pytest.param(
                "test", "Bulb", UpdateDeviceClass.FIRMWARE, "devices", id="firmware"
            ),
            pytest.param("test", "Bulb hub", None, "other", id="other"),
        ],
    )
    async def test_update_lands_in_its_category(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        integration: str,
        title: str,
        device_class: UpdateDeviceClass | None,
        category: str,
    ) -> None:
        update = SoftwareUpdate(
            "update.renamed_by_user", title=title, device_class=device_class
        )

        entry = await listed(hass, core_client, update, integration)

        assert (entry["platform"], entry["category"]) == (integration, category)

    async def test_a_store_repository_update_lands_under_the_store(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
    ) -> None:
        """An installed repository Core's Marketplace offers a newer release of."""
        card = stored(
            "someone/some-card", "plugin", installed="v1.0.0", last_version="v1.1.0"
        )
        await set_up_marketplace(hass, aioclient_mock, hass_storage, {"1": card})
        assert await async_setup_component(hass, "config", {})

        result = await manage_updates(core_client)

        [entry] = result["updates"]
        assert (entry["platform"], entry["category"]) == ("marketplace", "hacs")

    @pytest.mark.parametrize(
        ("kind", "title", "category"),
        [
            pytest.param(HassioCoreEntity, None, "core", id="core"),
            pytest.param(HassioOSEntity, None, "os", id="os"),
            pytest.param(HassioSupervisorEntity, None, "supervisor", id="sv"),
            pytest.param(HassioAddonEntity, OTHER_APP, "addons", id="app"),
        ],
    )
    async def test_a_supervisor_update_lands_in_its_category(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        either_client: HomeAssistantClient,
        web: Web,
        kind: type,
        title: str | None,
        category: str,
    ) -> None:
        entity_id = hassio_entity(hass, kind, title).entity_id

        result = await manage_updates(
            either_client, action="get", entity_ids=[entity_id]
        )

        assert (result["platform"], result["hassio_kind"]) == ("hassio", category)

    async def test_with_the_component_supervisor_updates_go_by_their_core_entity(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_core_client: HomeAssistantClient,
    ) -> None:
        """An app named like the Core update is still an app, and is not
        taken for the Core update a release analysis is read for."""
        core_title = hassio_entity(hass, HassioCoreEntity).title
        app = hassio_entity(hass, HassioAddonEntity, core_title).entity_id

        result = await manage_updates(
            component_core_client, action="get", entity_ids=[app]
        )

        assert result["hassio_kind"] == "addons"

    async def test_with_the_component_an_unloaded_supervisor_update_is_not_filed_by_title(
        self,
        hass: HomeAssistant,
        entity_registry: er.EntityRegistry,
        component_core_client: HomeAssistantClient,
    ) -> None:
        """Core restored it with no entity behind it, so Core's hassio classes
        say nothing about its kind; no Supervisor kind is guessed for it."""
        entry = entity_registry.async_get_or_create(
            "update", "hassio", "unloaded", suggested_object_id="unloaded"
        )
        entry.write_unavailable_state(hass)

        result = await manage_updates(
            component_core_client, action="get", entity_ids=[entry.entity_id]
        )

        assert (result["platform"], result["hassio_kind"]) == ("hassio", None)


class TestUpdateRows:
    """A listed update is Core's state, with what the component reads from
    Core's entity added."""

    async def test_every_attribute_core_wrote_reaches_the_row(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        update = SoftwareUpdate("update.thing", release_url=RELEASE_URL)

        entry = await listed(hass, core_client, update)

        state = hass.states.get("update.thing")
        assert state is not None
        assert entry.items() >= dict(state.attributes).items()

    async def test_features_are_named_after_core_feature_flags(
        self, hass: HomeAssistant, component_core_client: HomeAssistantClient
    ) -> None:
        update = SoftwareUpdate(
            "update.thing",
            features=INSTALL
            | UpdateEntityFeature.SPECIFIC_VERSION
            | UpdateEntityFeature.RELEASE_NOTES,
        )

        entry = await listed(hass, component_core_client, update)

        assert entry["features"] == ["install", "specific_version", "release_notes"]

    async def test_without_the_component_features_are_unknown_and_said_so(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))

        result = await manage_updates(core_client)

        [entry] = result["updates"]
        assert (entry["features"], entry["can_install"]) == (None, None)
        # Installed with its entry disabled looks the same, and needs no
        # reinstall; otherwise it is installed from the Marketplace.
        assert any(
            "HA-MCP File & YAML Tools" in w
            and "enable" in w
            and re.search(r"\binstall\b.*Marketplace", w)
            for w in result["warnings"]
        )

    @pytest.mark.parametrize("server", ["embedded", "standalone"])
    async def test_a_refused_update_list_keeps_the_reason_and_never_suggests_installing(
        self,
        hass: HomeAssistant,
        component_core_client: HomeAssistantClient,
        server: str,
        request: pytest.FixtureRequest,
    ) -> None:
        """An advertised bridge refused the request. A poorer list hides why."""
        if server == "embedded":
            request.getfixturevalue("embedded")
        await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))

        def refuse(msg: dict[str, Any]) -> None:
            raise HomeAssistantError("updates unavailable")

        with (
            before_handling(hass, "ha_mcp_tools/update_entities", refuse),
            pytest.raises(ToolError) as exc_info,
        ):
            await manage_updates(component_core_client)

        body = error_body(exc_info)
        assert body["component_path"] == "ha_mcp_tools/update_entities"
        assert "updates unavailable" in body["error"]["message"]
        assert body["ha_error_code"] == "home_assistant_error"
        assert "Marketplace" not in str(body)
        assert "service parameters" not in str(body)

    @pytest.mark.legacy_component_fallback
    async def test_a_refused_update_list_with_fallback_omits_install_advice(
        self, hass: HomeAssistant, component_core_client: HomeAssistantClient
    ) -> None:
        await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))

        def refuse(msg: dict[str, Any]) -> None:
            raise HomeAssistantError("updates unavailable")

        with before_handling(hass, "ha_mcp_tools/update_entities", refuse):
            result = await manage_updates(component_core_client)

        assert result["updates"][0]["features"] is None
        assert "supported_features" in str(result["warnings"])
        assert not re.search(r"\binstall\b", str(result["warnings"]), re.IGNORECASE)

    async def test_get_returns_the_row_list_returns(
        self, hass: HomeAssistant, component_core_client: HomeAssistantClient
    ) -> None:
        await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))
        [entry] = (await manage_updates(component_core_client))["updates"]

        result = await manage_updates(
            component_core_client, action="get", entity_ids=["update.thing"]
        )

        assert result.items() >= entry.items()

    async def test_a_restored_update_is_read_as_core_shows_it(
        self,
        hass: HomeAssistant,
        either_client: HomeAssistantClient,
        entity_registry: er.EntityRegistry,
    ) -> None:
        """Its integration did not set it up again; Home Assistant still has it."""
        await set_up_updates(hass)
        entity_id = restore_update(hass, entity_registry)

        result = await manage_updates(
            either_client, action="get", entity_ids=[entity_id]
        )

        state = hass.states.get(entity_id)
        assert state is not None
        assert result.items() >= dict(state.attributes).items()
        assert (result["state"], result["platform"]) == ("unavailable", "test")


async def test_get_names_an_update_entity_core_does_not_have(
    hass: HomeAssistant, either_client: HomeAssistantClient
) -> None:
    await set_up_updates(hass, SoftwareUpdate("update.exists"))

    with pytest.raises(ToolError) as exc_info:
        await manage_updates(either_client, action="get", entity_ids=["update.missing"])

    error = error_of(exc_info)
    assert error["code"] == "ENTITY_NOT_FOUND"
    assert error["message"] == "Update entity not found: update.missing"


async def test_a_skip_carries_the_context_core_ran_it_under(
    hass: HomeAssistant, either_client: HomeAssistantClient
) -> None:
    """Core answers each call with its context, which is passed on with the
    item: it finds the change in the logbook."""
    await set_up_updates(hass, SoftwareUpdate("update.thing"))

    result = await manage_updates(
        either_client, action="skip", entity_ids=["update.thing"]
    )

    state = hass.states.get("update.thing")
    assert state is not None
    [item] = result["results"]
    assert item["context"]["id"] == state.context.id


@pytest.mark.parametrize("server", ["embedded", "standalone"])
async def test_a_skip_core_applied_succeeds_when_the_read_back_fails(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    server: str,
    request: pytest.FixtureRequest,
) -> None:
    """Home Assistant saved the skip, so the bridge failing on the read after
    it is a warning: an error would invite repeating the write."""
    if server == "embedded":
        request.getfixturevalue("embedded")
    await set_up_updates(hass, SoftwareUpdate("update.thing"))
    reads: list[dict[str, Any]] = []

    def refuse_after_the_first(msg: dict[str, Any]) -> None:
        reads.append(msg)
        if len(reads) > 1:
            raise HomeAssistantError("updates unavailable")

    with before_handling(hass, "ha_mcp_tools/update_entities", refuse_after_the_first):
        result = await manage_updates(
            component_core_client, action="skip", entity_ids=["update.thing"]
        )

    state = hass.states.get("update.thing")
    assert state is not None
    assert state.attributes["skipped_version"] == "1.1.0"
    [item] = result["results"]
    assert item["success"] is True
    [warning] = [w for w in result["warnings"] if "could not be read back" in w]
    assert "updates unavailable" in warning
    assert "home_assistant_error" in warning
    assert "service parameters" not in warning
    assert "{" not in warning


async def answered(
    hass: HomeAssistant, call: asyncio.Task[Any], besides: set[asyncio.TimerHandle]
) -> None:
    """Return once Core has answered the refresh's call: the tool is done, or
    it waits on a timer due in about 15 seconds. Waits on wall time (the answer
    follows I/O with Core), a moment each round: a loop that never waits
    starves the thread that reads the Updates page."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        due = [h.when() - hass.loop.time() for h in timers(hass) - besides]
        if call.done() or any(14 < seconds <= 15 for seconds in due):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the refresh neither finished nor waited")


async def frontend_indexed(client: HomeAssistantClient) -> None:
    """List once, so the component has indexed the installed frontend: its
    first read arms a 15-second timer of its own, which ``answered`` would
    take for the refresh's wait."""
    await manage_updates(client)


async def refreshed(hass: HomeAssistant, client: HomeAssistantClient) -> dict[str, Any]:
    """A refresh's result, with Home Assistant's clock moved past the wait the
    tool takes once Core has answered the check."""
    await frontend_indexed(client)
    besides = timers(hass)
    call = asyncio.create_task(manage_updates(client, action="refresh"))
    try:
        await answered(hass, call, besides)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=15))
        result: dict[str, Any] = await call
    finally:
        if not call.done():
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
    return result


class TestPageListing:
    """With the component, ``list`` shows what the Updates page shows."""

    async def test_skipped_updates_are_counted_and_shown_only_when_asked(
        self, hass: HomeAssistant, component_core_client: HomeAssistantClient
    ) -> None:
        """The page hides skipped updates behind "Show skipped", whether or
        not they can be installed; one that cannot be installed still counts
        as available while it is not skipped."""
        await set_up_updates(
            hass,
            SoftwareUpdate("update.offered", features=INSTALL),
            SoftwareUpdate("update.passed_over", features=INSTALL),
            SoftwareUpdate("update.notice"),
            SoftwareUpdate("update.notice_passed_over"),
        )
        skipped = ["update.passed_over", "update.notice_passed_over"]
        await hass.services.async_call(
            "update", "skip", {"entity_id": skipped}, blocking=True
        )

        hidden = await manage_updates(component_core_client)
        shown = await manage_updates(component_core_client, include_skipped=True)

        assert (hidden["updates_available"], hidden["skipped_count"]) == (2, 2)
        assert sorted(row["entity_id"] for row in hidden["updates"]) == [
            "update.notice",
            "update.offered",
        ]
        assert sorted(row["entity_id"] for row in shown["updates"]) == sorted(
            ["update.notice", "update.offered", *skipped]
        )


class TestRefresh:
    """``refresh`` has every update checked, as the Updates page's "Check for
    updates" does, then lists what Home Assistant offers afterwards."""

    @pytest.mark.parametrize(
        ("restored", "alert"),
        [
            pytest.param(True, "update_integrations_not_loaded", id="none-loaded"),
            pytest.param(False, "no_update_entities", id="none-at-all"),
        ],
    )
    async def test_with_nothing_to_check_the_pages_own_alert_is_returned(
        self,
        hass: HomeAssistant,
        component_core_client: HomeAssistantClient,
        entity_registry: er.EntityRegistry,
        restored: bool,
        alert: str,
    ) -> None:
        """The page tells an installation whose update integrations are not
        loaded apart from one with no update entities; one fixed note said
        "no update entities" for both."""
        assert await async_setup_component(hass, "homeassistant", {})
        await set_up_updates(hass)
        if restored:
            restore_update(hass, entity_registry)

        result = await manage_updates(component_core_client, action="refresh")

        assert result["refreshed"] == 0
        assert result["alert"] == {
            "title": page_text(f"{alert}.title"),
            "text": page_text(f"{alert}.description"),
        }

    async def test_every_update_is_checked_and_the_new_offer_is_listed(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        assert await async_setup_component(hass, "homeassistant", {})
        first, second = SoftwareUpdate("update.first"), SoftwareUpdate("update.second")
        first.next_latest = "1.2.0"
        await set_up_updates(hass, first, second)

        result = await manage_updates(core_client, action="refresh")

        assert (first.checks, second.checks) == (1, 1)
        offered = {u["entity_id"]: u["latest_version"] for u in result["updates"]}
        assert offered["update.first"] == "1.2.0"

    async def test_a_version_supervisor_finds_on_its_delayed_check_is_listed(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        either_client: HomeAssistantClient,
    ) -> None:
        """Supervisor's updates check after their coordinator's debounce, once
        Core has answered the call; listed at once, the new Core is missed."""
        assert await async_setup_component(hass, "homeassistant", {})
        await offer_core_update(hass, hassio_updates, "2026.12.0")
        core = hassio_entity(hass, HassioCoreEntity).entity_id
        await frontend_indexed(either_client)
        besides = timers(hass)

        call = asyncio.create_task(manage_updates(either_client, action="refresh"))
        try:
            await answered(hass, call, besides)
            # Home Assistant's clock passes Supervisor's debounce, then the wait.
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
            await hass.async_block_till_done()
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=15))
            result = await call
        finally:
            if not call.done():
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

        offered = {u["entity_id"]: u["latest_version"] for u in result["updates"]}
        assert offered.get(core) == "2026.12.0"

    async def test_a_restored_update_is_not_asked_to_check(
        self,
        hass: HomeAssistant,
        either_client: HomeAssistantClient,
        entity_registry: er.EntityRegistry,
    ) -> None:
        """Its integration is not loaded; the Updates page skips it too."""
        assert await async_setup_component(hass, "homeassistant", {})
        await set_up_updates(hass, SoftwareUpdate("update.loaded"))
        restore_update(hass, entity_registry)

        result = await refreshed(hass, either_client)

        assert result["refreshed"] == 1

    async def test_a_refresh_carries_the_context_core_ran_the_check_under(
        self, hass: HomeAssistant, either_client: HomeAssistantClient
    ) -> None:
        assert await async_setup_component(hass, "homeassistant", {})
        await set_up_updates(hass, SoftwareUpdate("update.loaded"))
        calls = async_capture_events(hass, EVENT_CALL_SERVICE)

        result = await refreshed(hass, either_client)

        [check] = [call for call in calls if call.data["service"] == "update_entity"]
        assert result["context"]["id"] == check.context.id

    async def test_with_the_component_the_list_waits_as_the_page_check_does(
        self, hass: HomeAssistant, component_core_client: HomeAssistantClient
    ) -> None:
        """Nothing reports when the entities are done checking, so the page
        waits before it reads them; a list read at once misses a late answer."""
        assert await async_setup_component(hass, "homeassistant", {})
        await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))
        await frontend_indexed(component_core_client)
        besides = timers(hass)

        call = asyncio.create_task(
            manage_updates(component_core_client, action="refresh")
        )
        try:
            await answered(hass, call, besides)
            waiting = not call.done()
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=15))
            result = await call
        finally:
            if not call.done():
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

        assert waiting
        assert result["refreshed"] == 1

    async def test_with_no_update_entities_nothing_is_asked(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await set_up_updates(hass)
        with patch.object(
            core_client,
            "run_ws_command",
            AsyncMock(wraps=core_client.run_ws_command),
        ) as send:
            result = await manage_updates(core_client, action="refresh")

        assert result["refreshed"] == 0
        assert "note" in result
        assert "call_service" not in [c.args[0]["type"] for c in send.await_args_list]

    async def test_a_check_core_refuses_ends_the_call_with_core_answer(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """Core swallows an integration's failed check, so its refusal here is
        the missing ``homeassistant`` integration."""
        await set_up_updates(hass, SoftwareUpdate("update.thing"))

        with pytest.raises(ToolError) as exc_info:
            await manage_updates(core_client, action="refresh")

        with pytest.raises(HomeAssistantCommandError) as refused:
            await core_client.run_ws_command(
                {
                    "type": "call_service",
                    "domain": "homeassistant",
                    "service": "update_entity",
                    "service_data": {"entity_id": "update.thing"},
                }
            )
        assert error_body(exc_info)["ha_error_code"] == refused.value.code
        assert str(refused.value) in error_of(exc_info)["message"]


class TestReleaseChannel:
    """Supervisor's release channel, as the Updates page's Join beta / Leave
    beta sets it."""

    async def test_set_channel_writes_it_and_returns_the_old_and_new_one(
        self, core_supervisor: Supervisor, core_client: HomeAssistantClient
    ) -> None:
        core_supervisor.answer(
            "GET", "/supervisor/info", supervisor_info(UpdateChannel.STABLE)
        )
        core_supervisor.answer(
            "GET", "/supervisor/info", supervisor_info(UpdateChannel.BETA)
        )
        core_supervisor.answer("POST", "/supervisor/options")
        core_supervisor.answer("POST", "/supervisor/reload")

        result = await manage_updates(core_client, action="set_channel", channel="beta")

        assert core_supervisor.sent("POST", "/supervisor/options") == [
            {"channel": "beta"}
        ]
        assert core_supervisor.requests[1:3] == [
            ("POST", "/supervisor/options"),
            ("POST", "/supervisor/reload"),
        ]
        assert (result["previous_channel"], result["channel"]) == ("stable", "beta")

    async def test_set_channel_without_a_channel_is_refused(
        self, core_supervisor: Supervisor, core_client: HomeAssistantClient
    ) -> None:
        with pytest.raises(ToolError) as exc_info:
            await manage_updates(core_client, action="set_channel")

        assert error_of(exc_info)["code"] == "VALIDATION_MISSING_PARAMETER"
        assert core_supervisor.requests == []

    async def test_supervisor_refusal_of_a_channel_reaches_the_caller(
        self, core_supervisor: Supervisor, core_client: HomeAssistantClient
    ) -> None:
        core_supervisor.answer(
            "GET", "/supervisor/info", supervisor_info(UpdateChannel.STABLE)
        )
        refusal = (
            "expected UpdateChannel or one of 'stable', 'beta', 'dev' for "
            "dictionary value @ data['channel']. Got 'nightly'"
        )
        core_supervisor.refuse("POST", "/supervisor/options", refusal)

        with pytest.raises(ToolError) as exc_info:
            await manage_updates(core_client, action="set_channel", channel="nightly")

        assert refusal in error_of(exc_info)["message"]
        assert ("POST", "/supervisor/reload") not in core_supervisor.requests

    async def test_without_a_supervisor_set_channel_is_refused_with_cores_answer(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """Core has no Supervisor relay here; its own refusal reaches the caller."""
        with pytest.raises(HomeAssistantCommandError) as refused:
            await core_client.run_ws_command(
                {
                    "type": "supervisor/api",
                    "endpoint": "/supervisor/info",
                    "method": "get",
                }
            )

        with pytest.raises(ToolError) as exc_info:
            await manage_updates(core_client, action="set_channel", channel="beta")

        assert error_of(exc_info)["code"] == "RESOURCE_NOT_FOUND"
        assert error_body(exc_info)["ha_error_code"] == refused.value.code
        assert str(refused.value) in error_of(exc_info)["message"]

    async def test_list_carries_the_channel_supervisor_reports(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_core_client: HomeAssistantClient,
    ) -> None:
        result = await manage_updates(component_core_client)

        # The channel the fixture's Supervisor reports.
        assert result["channel"] == UpdateChannel.STABLE.value
        assert not any("channel" in w for w in result.get("warnings", []))

    async def test_a_channel_supervisor_refuses_to_report_is_a_warning_with_its_reason(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_core_client: HomeAssistantClient,
    ) -> None:
        """A hassio row means a Supervisor runs, so a missing channel is a read
        that failed; the list says so, with Supervisor's reason, instead of
        dropping it silently."""
        hassio_updates.refuse("GET", "/supervisor/info", "Supervisor is starting up")

        result = await manage_updates(component_core_client)

        assert any(row["platform"] == "hassio" for row in result["updates"])
        assert "channel" not in result
        # The Updates page asks Supervisor the same and lists without it.
        assert "supervisor/api: Supervisor is starting up" in result["warnings"]
        [warning] = [w for w in result["warnings"] if "channel" in w]
        assert warning.startswith("Supervisor's release channel could not be read (")
        assert "Supervisor is starting up" in warning


async def test_a_page_the_component_cannot_run_is_the_error(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    card_index: CardIndex,
) -> None:
    """A component command that fails is the error; the list is not answered
    from what an installation without the component gets."""
    card_index.frontend.unreadable()
    await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))

    with pytest.raises(ToolError) as exc_info:
        await manage_updates(component_core_client)
    with pytest.raises(HomeAssistantCommandError) as refused:
        await component_core_client.run_ws_command(
            {"type": "ha_mcp_tools/update_entities", "page": True}
        )

    assert str(refused.value) in error_of(exc_info)["message"]


@pytest.mark.parametrize(
    ("action", "names_groups"), [("install", True), ("skip", False)]
)
async def test_a_call_that_names_nothing_is_pointed_at_the_tools_parameters(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    action: str,
    names_groups: bool,
) -> None:
    """Core's refusal names its own target keys; the hint beside it names the
    tool's parameters, and ``groups`` only where the action takes it."""
    await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))

    with pytest.raises(ToolError) as refused:
        await manage_updates(component_core_client, action=action)

    error = error_of(refused)
    assert error["message"].startswith(f"update.{action}: ")
    assert "entity_ids" in error["suggestion"]
    assert ("groups" in error["suggestion"]) is names_groups


async def test_a_refusal_for_another_reason_gets_no_parameter_hint(
    component_core_client: HomeAssistantClient,
) -> None:
    """Without the update integration Core refuses the action itself, and
    naming the tool's parameters would point the caller the wrong way."""
    with pytest.raises(ToolError) as refused:
        await manage_updates(component_core_client, action="install")

    assert "HA-MCP hint" not in str(refused.value)
