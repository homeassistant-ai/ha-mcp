"""The Updates page and the update dialog as the component runs them from the
installed frontend (``ha_mcp_tools/update_entities`` with ``page``, and
``ha_mcp_tools/update_installs``), on real Core."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.hassio import config_entry
from homeassistant.components.hassio.entity import (
    HassioAddonEntity,
    HassioCoreEntity,
)
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools import card_definitions as cd
from custom_components.ha_mcp_tools import updates_page

from ._card_definitions_core import fresh_card_state as fresh_card_state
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
    result = await hass.config_entries.flow.async_init(
        "template", context={"source": "user"}
    )
    for answer in (
        {"next_step_id": "update"},
        {
            "name": name,
            "installed_version": "1.0",
            "latest_version": "2.0",
            "install": [{"event": "lamp_installed"}],
        },
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], answer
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


def _newer_code(code: str) -> str:
    """A frontend file's ``code`` as the 20261223.0 build writes it: an imported
    call as ``a.b(`` instead of ``(0,a.b)(``, and the dialog's install starting
    with the entity id. As long as before, for the source maps."""
    code = re.sub(
        r"(?<==)\(0,([\w$]+\.[\w$]+)\)\(|\(0,([\w$]+\.[\w$]+)\)\(",
        lambda m: f"{m[1]}(".ljust(len(m[0])) if m[1] else f"{m[2]}(".rjust(len(m[0])),
        code,
    )
    return re.sub(
        r"(async _handleInstall\(\)\{const )([\w$]+=\{entity_id:)"
        r"(this\.stateObj\.entity_id)(\};.*?) {4}",
        r"\1_=\3,\2_\4",
        code,
    )


@pytest.mark.parametrize("core_versions", [("2026.11.1", "2026.11.2")])
async def test_a_build_that_writes_its_calls_the_newer_way_answers_the_same(
    hass: HomeAssistant,
    hassio_updates: Supervisor,
    component_ws: MockHAClientWebSocket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The installed frontend's own code, rewritten the way the 20261223.0
    build writes its imported calls and starts the dialog's install."""
    lamp = await template_update(hass, "Lamp")
    ids = [
        hassio_entity(hass, HassioCoreEntity).entity_id,
        hassio_entity(hass, HassioAddonEntity, OTHER_APP).entity_id,
        lamp,
    ]

    async def answers() -> tuple[Any, Any]:
        cd.reset_card_definitions_state()
        return await page_of(component_ws), await ws_result(
            component_ws, "ha_mcp_tools/update_installs", entity_ids=ids
        )

    installed = await answers()
    read_text = Path.read_text
    rewritten = []

    def newer_text(path: Path, *args: Any, **kwargs: Any) -> str:
        text = read_text(path, *args, **kwargs)
        if path.suffix != ".js":
            return text
        newer = _newer_code(text)
        assert len(newer) == len(text)
        rewritten.append("_handleInstall(){const _=this.stateObj" in newer)
        return newer

    monkeypatch.setattr(Path, "read_text", newer_text)

    assert await answers() == installed
    assert any(rewritten), "the pinned build is written the newer way: drop this test"


async def test_a_module_gets_the_imports_guarded_by_the_apps_runtime_id(
    hass: HomeAssistant,
) -> None:
    """A module imports some helpers only when webpack's runtime id is the
    app's; without it, the first call that needs one fails."""
    build = await cd.async_frontend_build(hass)
    module_id = build.module_at("src/data/trace.ts")
    assert module_id
    assert re.search(r'if\("\d+"==[\w$]+\.j\)', build.module_body(module_id))
    name = build.export_where(module_id, lambda code: '"trigger/"' in code)
    assert name

    assert build.run_export(module_id, name, "trigger/0") is True
    assert build.run_export(module_id, name, "action/0") is False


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
        assert reply["error"]["message"] == updates_page.PAGE_NOT_FOUND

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
        assert reply["error"]["message"] == updates_page.DIALOG_NOT_FOUND

    async def test_a_backup_setting_that_fails_to_load_fails_the_installs(
        self,
        hass: HomeAssistant,
        hassio_updates: Supervisor,
        component_ws: MockHAClientWebSocket,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The dialog's own code catches a failed load and starts its backup
        toggle off; read that way, an install would skip the backup the
        user's setting asks for."""
        monkeypatch.setattr(config_entry, "async_get_update_options", lambda hass: None)
        app = hassio_entity(hass, HassioAddonEntity, OTHER_APP).entity_id

        reply = await ws_call(
            component_ws, "ha_mcp_tools/update_installs", entity_ids=[app]
        )

        assert reply["success"] is False
