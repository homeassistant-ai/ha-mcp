"""The Updates page and the update dialog as the component runs them from the
installed frontend (``ha_mcp_tools/update_entities`` with ``page``, and
``ha_mcp_tools/update_installs``), on real Core."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.hassio.entity import (
    HassioAddonEntity,
    HassioCoreEntity,
)
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.components.websocket_api.const import ERR_TIMEOUT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools import page_host, updates_page

from ._card_definitions_core import fresh_card_state as fresh_card_state
from ._command_faults import before_handling, unanswered
from ._component_core import ws_call, ws_result
from ._hassio_updates_core import OTHER_APP, hassio_entity
from ._hassio_updates_core import core_versions as core_versions
from ._hassio_updates_core import hassio_updates as hassio_updates
from ._tools_addons_core import Supervisor
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app
from ._tools_updates_core import (
    SoftwareUpdate,
    page_text,
    set_up_platforms,
    set_up_updates,
)

# Every test runs the installed frontend's own code.
pytestmark = pytest.mark.usefixtures("fresh_card_state")

INSTALL = UpdateEntityFeature.INSTALL


async def template_update(hass: HomeAssistant, name: str) -> str:
    """An installable update entity of Core's template integration, made
    through its config flow; its entity_id."""
    flow = hass.config_entries.flow
    result = await flow.async_init("template", context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "update"})
    form = result["data_schema"]
    assert form is not None
    install = {"install": [{"event": "lamp_installed"}]}
    # Since 2027.1 the form keeps the install action in a section (always
    # so once 2027.1 is released).
    in_section = "install_options" in form.schema
    result = await flow.async_configure(
        result["flow_id"],
        {
            "name": name,
            "installed_version": "1.0",
            "latest_version": "2.0",
            **({"install_options": install} if in_section else install),
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    [entity] = er.async_entries_for_config_entry(
        er.async_get(hass), result["result"].entry_id
    )
    return entity.entity_id


async def page_of(ws: MockHAClientWebSocket) -> dict[str, Any]:
    result = await ws_result(ws, "ha_mcp_tools/update_entities", page=True)
    page: dict[str, Any] = result["page"]
    return page


class TestPage:
    async def test_installable_updates_are_grouped_by_their_integration(
        self, hass: HomeAssistant, component_ws: MockHAClientWebSocket
    ) -> None:
        """The page gives each integration one group with its own update
        button; an update that cannot be installed is listed apart."""
        await set_up_platforms(
            hass,
            {
                "lamps": [
                    SoftwareUpdate("update.lamp_one", features=INSTALL),
                    SoftwareUpdate("update.lamp_two", features=INSTALL),
                ],
                "router": [
                    SoftwareUpdate("update.router", features=INSTALL),
                    SoftwareUpdate("update.router_modem"),
                ],
            },
        )

        page = await page_of(component_ws)

        groups = {g["key"]: g for g in page["groups"]}
        assert {key: sorted(g["entity_ids"]) for key, g in groups.items()} == {
            "lamps": ["update.lamp_one", "update.lamp_two"],
            "router": ["update.router"],
        }
        assert all(g["show_update_button"] for g in groups.values())
        assert page["not_installable"] == ["update.router_modem"]

    async def test_a_skipped_update_is_in_the_skipped_list_only(
        self, hass: HomeAssistant, component_ws: MockHAClientWebSocket
    ) -> None:
        await set_up_updates(
            hass,
            SoftwareUpdate("update.offered", features=INSTALL),
            SoftwareUpdate("update.passed_over", features=INSTALL),
        )
        await hass.services.async_call(
            "update", "skip", {"entity_id": "update.passed_over"}, blocking=True
        )

        page = await page_of(component_ws)

        assert [g["entity_ids"] for g in page["groups"]] == [["update.offered"]]
        assert page["skipped"] == ["update.passed_over"]

    @pytest.mark.parametrize("core_versions", [("2026.11.1", "2026.11.2")])
    async def test_the_core_update_sits_in_a_group_without_a_button_and_apps_share_one(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_ws: MockHAClientWebSocket,
    ) -> None:
        """Core is installed from its own dialog; the apps share one button."""
        core = hassio_entity(hass, HassioCoreEntity).entity_id
        app = hassio_entity(hass, HassioAddonEntity, OTHER_APP).entity_id

        page = await page_of(component_ws)

        listed = {eid: group for group in page["groups"] for eid in group["entity_ids"]}
        assert listed[core]["show_update_button"] is False
        assert listed[app]["show_update_button"] is True
        assert listed[app]["key"] != listed[core]["key"]

    @pytest.mark.parametrize("core_versions", [("2026.11.1", "2026.11.2")])
    async def test_groups_carry_the_titles_the_page_shows(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_ws: MockHAClientWebSocket,
    ) -> None:
        """Home Assistant's own group and the apps group are titled by the
        frontend's texts, an integration's group by Core's title for it."""
        lamp = await template_update(hass, "Lamp")
        core = hassio_entity(hass, HassioCoreEntity).entity_id
        app = hassio_entity(hass, HassioAddonEntity, OTHER_APP).entity_id
        titles = await async_get_translations(hass, "en", "title", {"template"})

        page = await page_of(component_ws)

        title = {eid: g["title"] for g in page["groups"] for eid in g["entity_ids"]}
        assert (title[core], title[app], title[lamp]) == (
            page_text("group_system"),
            page_text("group_apps"),
            titles["component.template.title"],
        )


async def test_release_notes_that_do_not_load_block_no_install(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """One update's notes, often read from its vendor's site, must not stop the
    installs of all updates asked for with it."""
    with_notes = INSTALL | UpdateEntityFeature.RELEASE_NOTES
    await set_up_updates(
        hass,
        SoftwareUpdate("update.notes_fail", features=with_notes),
        SoftwareUpdate("update.other", features=INSTALL),
    )

    def refuse(msg: dict[str, Any]) -> None:
        raise HomeAssistantError("the vendor's site did not answer")

    with before_handling(hass, "update/release_notes", refuse):
        result = await ws_result(
            component_ws,
            "ha_mcp_tools/update_installs",
            entity_ids=["update.notes_fail", "update.other"],
        )

    disabled = {eid: i["button_disabled"] for eid, i in result["installs"].items()}
    assert disabled == {"update.notes_fail": False, "update.other": False}


class TestUnreadableCode:
    """A frontend whose code the component no longer finds, or whose code
    fails, is the command's error: nothing is answered from a guess."""

    async def test_a_build_without_the_page_fails_the_page(
        self,
        hass: HomeAssistant,
        component_ws: MockHAClientWebSocket,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))
        monkeypatch.setattr(updates_page, "PAGE_SOURCE", "src/panels/gone.ts")

        reply = await ws_call(component_ws, "ha_mcp_tools/update_entities", page=True)

        assert reply["success"] is False
        assert "has no src/panels/gone.ts module" in reply["error"]["message"]

    async def test_a_build_without_the_dialog_fails_the_installs(
        self,
        hass: HomeAssistant,
        component_ws: MockHAClientWebSocket,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await set_up_updates(hass, SoftwareUpdate("update.thing", features=INSTALL))
        monkeypatch.setattr(updates_page, "DIALOG_SOURCE", "src/dialogs/gone.ts")

        reply = await ws_call(
            component_ws, "ha_mcp_tools/update_installs", entity_ids=["update.thing"]
        )

        assert reply["success"] is False
        assert "has no src/dialogs/gone.ts module" in reply["error"]["message"]

    async def test_a_backup_setting_that_fails_to_load_fails_the_installs(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_ws: MockHAClientWebSocket,
    ) -> None:
        """The dialog's own code catches a failed load and starts its backup
        toggle off; read that way, an install would skip the backup the
        user's setting asks for."""
        app = hassio_entity(hass, HassioAddonEntity, OTHER_APP).entity_id

        def refuse(msg: dict[str, Any]) -> None:
            raise HomeAssistantError("the settings did not load")

        with before_handling(hass, "hassio/update/config/info", refuse):
            reply = await ws_call(
                component_ws, "ha_mcp_tools/update_installs", entity_ids=[app]
            )

        assert reply["success"] is False
        assert "the settings did not load" in reply["error"]["message"]

    async def test_a_backup_setting_core_is_too_slow_for_fails_the_installs(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_ws: MockHAClientWebSocket,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The dialog reads no answer as a setting that is off, too."""
        monkeypatch.setattr(page_host, "ANSWER_SECONDS", 0.2)
        app = hassio_entity(hass, HassioAddonEntity, OTHER_APP).entity_id

        async with unanswered(hass, "hassio/update/config/info", monkeypatch):
            reply = await ws_call(
                component_ws, "ha_mcp_tools/update_installs", entity_ids=[app]
            )

        assert reply["success"] is False
        assert reply["error"]["code"] == ERR_TIMEOUT
