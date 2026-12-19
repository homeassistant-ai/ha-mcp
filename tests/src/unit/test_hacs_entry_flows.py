"""The Marketplace config entry's own flows through the store tools: the GitHub
sign-in (its reconfigure flow) and the download source (its options flow).

The Marketplace and its flows are Core's own (``_hacs_marketplace``). GitHub
answers only where a test serves it (``_hacs_actions_core``). ``flow_client``
runs each test with the component, where Core's own flow tools answer, and
without it, where Core's REST flow endpoints do.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.marketplace import (
    async_setup_entry as setup_marketplace,
)
from homeassistant.components.marketplace.const import CONF_PROFILE
from homeassistant.components.marketplace.const import DOMAIN as MARKETPLACE
from homeassistant.components.marketplace.profiles import DEFAULT_PROFILE, PROFILES
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import HomeAssistantWebSocketClient
from ha_mcp.tools.tools_hacs import HacsTools

from ._command_faults import dropped_on, unanswered
from ._hacs_actions_core import (
    USER_CODE,
    add_connected_marketplace,
    serve_github_sign_in,
)
from ._hacs_marketplace import (
    CARD_ID,
    pooled_socket,
    set_up_marketplace,
    stored,
    suggestions,
)
from ._mock_flow_integration import answer_translations
from ._tool_errors import rejected_call_body

REPOSITORIES = {CARD_ID: stored("piitaya/lovelace-mushroom", "plugin")}
PENDING = {"error": "authorization_pending"}
CONFIRMED = {"access_token": "gho_token", "token_type": "bearer", "scope": ""}
INFO = "marketplace/info"


def _profile(step: dict[str, Any]) -> dict[str, Any]:
    """The download-source field of Core's form, in either shape Core serves
    it: its formatted ``fields``, or the REST step's ``data_schema``."""
    fields = step["fields"] if "fields" in step else step["data_schema"]
    field: dict[str, Any] = next(f for f in fields if f["name"] == CONF_PROFILE)
    return field


def _shown(field: dict[str, Any]) -> Any:
    """The value the form shows in ``field``."""
    if "suggested_value" in field:
        return field["suggested_value"]
    return field["description"]["suggested_value"]


def _choices(field: dict[str, Any]) -> list[str]:
    choices: list[str] = field["selector"]["select"]["options"]
    return choices


WITH_COMPONENT = pytest.mark.parametrize(
    "flow_client", ["with_component"], indirect=True
)


@pytest.fixture
def tools(flow_client: HomeAssistantClient) -> HacsTools:
    return HacsTools(flow_client)


@pytest.fixture
async def socket(core_client: HomeAssistantClient) -> HomeAssistantWebSocketClient:
    return await pooled_socket(core_client)


@pytest.fixture(autouse=True)
async def flows(hass: HomeAssistant) -> None:
    """Core's config-entry flow API, its flow tools (``llm``) and the flow
    strings the frontend reads, which every Home Assistant serves."""
    for domain in ("config", "llm"):
        assert await async_setup_component(hass, domain, {})
    answer_translations(hass)


@pytest.fixture
async def marketplace(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> AsyncIterator[MockConfigEntry]:
    """The Marketplace, set up by Core with GitHub unreachable."""
    entry = await set_up_marketplace(hass, aioclient_mock, hass_storage, REPOSITORIES)
    try:
        yield entry
    finally:
        # Without the component a saved source returns before Core's reload ends.
        await hass.async_block_till_done()
        await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("ha_manage_hacs", {"action": "connect_github"}),
        ("ha_manage_hacs", {"action": "set_download_source"}),
        ("ha_get_hacs_info", {"action": "download_source"}),
    ],
    ids=["connect_github", "set_download_source", "download_source"],
)
async def test_a_flow_action_without_a_marketplace_entry_is_a_missing_component(
    hass: HomeAssistant, tools: HacsTools, tool: str, arguments: dict[str, Any]
) -> None:
    """The flows are the Marketplace entry's; with no entry there is none to
    open, and the answer says where to look for why."""
    body = await rejected_call_body(getattr(tools, tool)(**arguments))

    assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert any("why the Marketplace is not loaded" in s for s in suggestions(body))
    assert hass.config_entries.async_entries(MARKETPLACE) == []


class TestConnectGitHub:
    """The GitHub sign-in is the Marketplace entry's reconfigure flow, one
    step per call (#3127)."""

    @staticmethod
    async def _signing_in(
        hass: HomeAssistant,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
        *token_answers: dict[str, Any],
    ) -> MockConfigEntry:
        """The Marketplace, GitHub answering the device sign-in."""
        serve_github_sign_in(aioclient_mock, *token_answers)
        return await set_up_marketplace(
            hass, aioclient_mock, hass_storage, REPOSITORIES
        )

    @staticmethod
    def _open(hass: HomeAssistant) -> set[str]:
        return {f["flow_id"] for f in hass.config_entries.flow.async_progress()}

    @staticmethod
    async def _flow_id(tools: HacsTools) -> str:
        opened = await tools.ha_manage_hacs(action="connect_github")
        flow_id: str = opened["data"]["flow_id"]
        return flow_id

    async def test_the_flow_opens_at_its_first_step_and_can_be_ended(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        opened = (await tools.ha_manage_hacs(action="connect_github"))["data"]
        assert (opened["step"]["type"], opened["step"]["step_id"]) == (
            "form",
            "reconfigure",
        )
        assert opened["flow_id"] in self._open(hass)

        ended = await tools.ha_manage_hacs(
            action="connect_github", flow_id=opened["flow_id"], abort=True
        )
        assert ended["data"]["aborted"] is True
        assert opened["flow_id"] not in self._open(hass)

    async def test_an_ended_flow_says_nothing_about_github(
        self,
        hass: HomeAssistant,
        flow_client: HomeAssistantClient,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
    ) -> None:
        """Seen live: on an instance GitHub was connected to all along, a call
        with the flow_id of an aborted sign-in answered that GitHub is
        connected, as if that sign-in had finished."""
        entry = add_connected_marketplace(
            hass, aioclient_mock, hass_storage, REPOSITORIES
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        tools = HacsTools(flow_client)
        try:
            opened = await tools.ha_manage_hacs(action="connect_github")
            flow_id = opened["data"]["flow_id"]
            await tools.ha_manage_hacs(
                action="connect_github", flow_id=flow_id, abort=True
            )
            body = await rejected_call_body(
                tools.ha_manage_hacs(action="connect_github", flow_id=flow_id)
            )
        finally:
            await hass.async_block_till_done()
            await hass.config_entries.async_unload(entry.entry_id)

        assert "github_connected" not in body

    async def test_the_code_comes_back_before_it_is_entered(
        self,
        hass: HomeAssistant,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
        tools: HacsTools,
    ) -> None:
        """Core's progress step, which gives GitHub's URL and the code, is
        returned while GitHub waits for the user, again on the next call; the
        flow stays open."""
        entry = await self._signing_in(hass, aioclient_mock, hass_storage, PENDING)
        try:
            flow_id = await self._flow_id(tools)
            device = (
                await tools.ha_manage_hacs(action="connect_github", flow_id=flow_id)
            )["data"]["step"]
            again = (
                await tools.ha_manage_hacs(action="connect_github", flow_id=flow_id)
            )["data"]["step"]
            still_open = flow_id in self._open(hass)
            await tools.ha_manage_hacs(
                action="connect_github", flow_id=flow_id, abort=True
            )
        finally:
            await hass.async_block_till_done()
            await hass.config_entries.async_unload(entry.entry_id)

        assert (device["type"], device["step_id"]) == ("progress", "device")
        assert USER_CODE in str(device)
        assert again == device
        assert still_open

    @WITH_COMPONENT
    async def test_the_outcome_comes_once_the_code_is_entered(
        self,
        hass: HomeAssistant,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
        tools: HacsTools,
    ) -> None:
        """Once the user entered the code, the next call ends the flow and
        reads the outcome from the Marketplace after Core's reload."""
        entry = await self._signing_in(
            hass, aioclient_mock, hass_storage, PENDING, CONFIRMED
        )
        try:
            flow_id = await self._flow_id(tools)
            await tools.ha_manage_hacs(action="connect_github", flow_id=flow_id)
            # GitHub's interval passes and the code is checked again.
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
            await hass.async_block_till_done()
            outcome = (
                await tools.ha_manage_hacs(action="connect_github", flow_id=flow_id)
            )["data"]
        finally:
            await hass.async_block_till_done()
            await hass.config_entries.async_unload(entry.entry_id)

        assert outcome["github_connected"] is True
        assert outcome["entry_state"] == ConfigEntryState.LOADED.value
        assert flow_id not in self._open(hass)

    @WITH_COMPONENT
    async def test_a_code_confirmed_at_once_ends_the_sign_in_in_that_call(
        self,
        hass: HomeAssistant,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
        tools: HacsTools,
        socket: HomeAssistantWebSocketClient,
    ) -> None:
        """Core runs the flow on to its end when GitHub confirms before the
        progress step is shown; the call returns that end, not a step."""
        entry = await self._signing_in(hass, aioclient_mock, hass_storage, CONFIRMED)
        try:
            flow_id = await self._flow_id(tools)
            outcome = (
                await tools.ha_manage_hacs(action="connect_github", flow_id=flow_id)
            )["data"]
            await hass.async_block_till_done()
            info = await socket.send_command(INFO)
        finally:
            await hass.async_block_till_done()
            await hass.config_entries.async_unload(entry.entry_id)

        assert outcome["github_connected"] is True
        assert outcome["step"]["type"] == "abort"
        assert info["result"]["github_connected"] is True

    @WITH_COMPONENT
    async def test_the_outcome_waits_for_the_reload_with_the_new_token(
        self,
        hass: HomeAssistant,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
        tools: HacsTools,
    ) -> None:
        """Core reloads the Marketplace with the token as the flow ends, and
        it answers nothing until set up again: a status read while that setup
        runs says nothing about the sign-in."""
        entered, release = asyncio.Event(), asyncio.Event()

        async def held_setup(core: HomeAssistant, entry: MockConfigEntry) -> Any:
            entered.set()
            await release.wait()
            return await setup_marketplace(core, entry)

        entry = await self._signing_in(hass, aioclient_mock, hass_storage, CONFIRMED)
        try:
            flow_id = await self._flow_id(tools)
            with patch(
                "homeassistant.components.marketplace.async_setup_entry",
                side_effect=held_setup,
            ):
                call = asyncio.create_task(
                    tools.ha_manage_hacs(action="connect_github", flow_id=flow_id)
                )
                reloading = asyncio.ensure_future(entered.wait())
                await asyncio.wait(
                    {call, reloading}, return_when=asyncio.FIRST_COMPLETED
                )
                reloading.cancel()
                # Time for a call that does not wait to read the Marketplace.
                for _ in range(100):
                    await asyncio.sleep(0)
                waited = not call.done()
                release.set()
                outcome = (await call)["data"]
        finally:
            release.set()
            await hass.config_entries.async_unload(entry.entry_id)

        assert waited
        assert outcome["github_connected"] is True

    @WITH_COMPONENT
    async def test_a_reload_that_fails_with_the_new_token_is_named(
        self,
        hass: HomeAssistant,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
        tools: HacsTools,
    ) -> None:
        """The Marketplace answers nothing after a reload that failed: the
        call passes on the state and the reason Core gives the entry."""
        entry = await self._signing_in(hass, aioclient_mock, hass_storage, CONFIRMED)
        try:
            flow_id = await self._flow_id(tools)
            with patch(
                "homeassistant.components.marketplace.async_setup_entry",
                side_effect=ConfigEntryError("GitHub refused the token"),
            ):
                outcome = await tools.ha_manage_hacs(
                    action="connect_github", flow_id=flow_id
                )
        finally:
            await hass.async_block_till_done()
            await hass.config_entries.async_unload(entry.entry_id)

        failed = ConfigEntryState.SETUP_ERROR.value
        reason = "GitHub refused the token"
        assert outcome["data"]["github_connected"] is None
        assert outcome["data"]["entry_state"] == failed
        assert outcome["data"]["entry_reason"] == reason
        assert any(failed in w and reason in w for w in outcome["warnings"])

    @pytest.mark.parametrize("fault", ["unanswered", "dropped"])
    async def test_a_finished_sign_in_whose_status_read_gets_no_answer_says_so(
        self,
        hass: HomeAssistant,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
        tools: HacsTools,
        socket: HomeAssistantWebSocketClient,
        monkeypatch: pytest.MonkeyPatch,
        fault: str,
    ) -> None:
        """The flow has ended when the Marketplace is asked about GitHub, so
        a status read that gets no answer cannot fail the sign-in."""
        entry = await self._signing_in(hass, aioclient_mock, hass_storage, CONFIRMED)
        try:
            flow_id = await self._flow_id(tools)
            async with AsyncExitStack() as faults:
                if fault == "unanswered":
                    await faults.enter_async_context(
                        unanswered(hass, INFO, monkeypatch)
                    )
                else:
                    faults.enter_context(dropped_on(hass, INFO, socket))
                outcome = await tools.ha_manage_hacs(
                    action="connect_github", flow_id=flow_id
                )
        finally:
            await hass.async_block_till_done()
            await hass.config_entries.async_unload(entry.entry_id)

        assert outcome["data"]["github_connected"] is None
        assert any("github_connected" in w for w in outcome["warnings"])
        assert flow_id not in self._open(hass)

    async def test_a_sign_in_github_refuses_fails_with_cores_ending_step(
        self,
        hass: HomeAssistant,
        aioclient_mock: AiohttpClientMocker,
        hass_storage: dict[str, Any],
        tools: HacsTools,
    ) -> None:
        entry = await self._signing_in(
            hass,
            aioclient_mock,
            hass_storage,
            {"error": "expired_token", "error_description": "The code expired"},
        )
        try:
            flow_id = await self._flow_id(tools)
            body = await rejected_call_body(
                tools.ha_manage_hacs(action="connect_github", flow_id=flow_id)
            )
        finally:
            await hass.async_block_till_done()
            await hass.config_entries.async_unload(entry.entry_id)

        assert body["github_connected"] is False
        assert body["step"]["reason"] == "activation_failed"
        assert flow_id not in self._open(hass)


class TestDownloadSource:
    """The panel's Download source is the Marketplace entry's options flow:
    one form whose select names the download profiles, answered one step per
    call."""

    @staticmethod
    def _open(hass: HomeAssistant) -> set[str]:
        return {f["flow_id"] for f in hass.config_entries.options.async_progress()}

    async def test_the_read_is_cores_options_form_with_the_saved_source_shown(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        """Core's choices, the saved one as the form shows it, from a flow
        that is ended afterwards."""
        mirror = next(p for p in PROFILES if p != DEFAULT_PROFILE)
        hass.config_entries.async_update_entry(
            marketplace, options={CONF_PROFILE: mirror}
        )

        result = (await tools.ha_get_hacs_info(action="download_source"))["data"]

        field = _profile(result["flow_preview"])
        assert _choices(field) == list(PROFILES)
        assert _shown(field) == mirror
        assert self._open(hass) == set()

    @WITH_COMPONENT
    async def test_each_source_carries_cores_help_and_the_label_naming_who_runs_it(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        """A mirror is run by a third party; Core names who in each option's
        label, which the panel shows and the user chooses by."""
        result = (await tools.ha_get_hacs_info(action="download_source"))["data"]

        options = await async_get_translations(hass, "en", "options", [MARKETPLACE])
        selector = await async_get_translations(hass, "en", "selector", [MARKETPLACE])
        help_key = f"component.{MARKETPLACE}.options.step.init.data_description"
        label_key = f"component.{MARKETPLACE}.selector.{CONF_PROFILE}.options"
        field = _profile(result["flow_preview"])
        assert field["description"] == options[f"{help_key}.{CONF_PROFILE}"]
        assert field["option_labels"] == {
            profile: selector[f"{label_key}.{profile}"] for profile in PROFILES
        }

    async def test_the_first_call_returns_cores_form_and_saves_nothing(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        before = dict(marketplace.options)
        opened = (await tools.ha_manage_hacs(action="set_download_source"))["data"]

        assert (opened["step"]["type"], opened["step"]["step_id"]) == ("form", "init")
        assert _profile(opened["step"])
        assert opened["flow_id"] in self._open(hass)
        assert dict(marketplace.options) == before

    async def test_a_chosen_source_is_saved_and_read_back_once_reloaded(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        opened = (await tools.ha_manage_hacs(action="set_download_source"))["data"]
        field = _profile(opened["step"])
        other = next(o for o in _choices(field) if o != _shown(field))

        saved = (
            await tools.ha_manage_hacs(
                action="set_download_source",
                flow_id=opened["flow_id"],
                config={CONF_PROFILE: other},
            )
        )["data"]
        read = (await tools.ha_get_hacs_info(action="download_source"))["data"]

        assert marketplace.options[CONF_PROFILE] == other
        assert saved["step"]["type"] == "create_entry"
        # The write reads the form back under the read's own name.
        assert _shown(_profile(saved["flow_preview"])) == other
        assert _shown(_profile(read["flow_preview"])) == other
        assert self._open(hass) == set()

    @WITH_COMPONENT
    async def test_a_reload_that_leaves_the_marketplace_unloaded_is_reported(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        """Core saves the source and reloads; a setup that then fails leaves
        the Marketplace unloaded, which the call must not pass off as done."""
        opened = (await tools.ha_manage_hacs(action="set_download_source"))["data"]
        field = _profile(opened["step"])
        other = next(o for o in _choices(field) if o != _shown(field))

        with patch(
            "homeassistant.components.marketplace.async_setup_entry",
            side_effect=ConfigEntryError("GitHub refused the download source"),
        ):
            saved = await tools.ha_manage_hacs(
                action="set_download_source",
                flow_id=opened["flow_id"],
                config={CONF_PROFILE: other},
            )

        assert marketplace.state is ConfigEntryState.SETUP_ERROR
        assert saved["data"]["entry_state"] == ConfigEntryState.SETUP_ERROR.value
        assert any(ConfigEntryState.SETUP_ERROR.value in w for w in saved["warnings"])

    @WITH_COMPONENT
    async def test_a_changed_source_is_reported_as_an_update_and_reloaded(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        mirror = next(p for p in PROFILES if p != DEFAULT_PROFILE)

        saved = (
            await tools.ha_manage_hacs(
                action="set_download_source", config={CONF_PROFILE: mirror}
            )
        )["data"]

        assert saved["entry_updated"] is True
        assert saved["entry_state"] == ConfigEntryState.LOADED.value

    @WITH_COMPONENT
    async def test_the_source_already_in_use_is_saved_as_no_change(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        """Core changes nothing for the source already saved, and says so."""
        hass.config_entries.async_update_entry(
            marketplace, options={CONF_PROFILE: DEFAULT_PROFILE}
        )

        saved = (
            await tools.ha_manage_hacs(
                action="set_download_source", config={CONF_PROFILE: DEFAULT_PROFILE}
            )
        )["data"]

        assert marketplace.options[CONF_PROFILE] == DEFAULT_PROFILE
        assert saved["entry_updated"] is False
        assert _shown(_profile(saved["flow_preview"])) == DEFAULT_PROFILE

    async def test_a_source_core_does_not_offer_is_cores_refusal(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        before = dict(marketplace.options)
        await rejected_call_body(
            tools.ha_manage_hacs(
                action="set_download_source", config={CONF_PROFILE: "nowhere"}
            )
        )
        assert dict(marketplace.options) == before

    async def test_an_aborted_flow_leaves_the_source_alone(
        self, hass: HomeAssistant, marketplace: MockConfigEntry, tools: HacsTools
    ) -> None:
        before = dict(marketplace.options)
        opened = (await tools.ha_manage_hacs(action="set_download_source"))["data"]
        ended = (
            await tools.ha_manage_hacs(
                action="set_download_source", flow_id=opened["flow_id"], abort=True
            )
        )["data"]

        assert ended["aborted"] is True
        assert opened["flow_id"] not in self._open(hass)
        assert dict(marketplace.options) == before
