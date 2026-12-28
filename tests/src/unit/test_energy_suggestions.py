"""The meters Settings > Energy suggests come from the installed frontend's code.

Core's recorder lists the sum statistics of the sensors set up here, Core's
energy integration holds the preferences, and the installed frontend's own Energy
page decides; nothing of the frontend is written here.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.frontend.storage import UserStore, async_user_store
from homeassistant.components.recorder import Recorder
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockUser

from custom_components.ha_mcp_tools import energy_suggestions
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_advice import COMPONENT_VIA_MARKETPLACE
from ha_mcp.tools.tools_energy import EnergyTools

from ._card_definitions_core import cd
from ._card_definitions_core import fresh_card_state as fresh_card_state

_ENERGY = {
    "device_class": "energy",
    "state_class": "total_increasing",
    "unit_of_measurement": "kWh",
}
_METERS = ("sensor.fridge_energy", "sensor.oven_energy", "sensor.boiler_energy")


async def _meters(
    hass: HomeAssistant, hass_storage: dict[str, Any], *, configured: bool = True
) -> None:
    """Three meters; with ``configured``, saved prefs that hold the fridge."""
    if configured:
        hass_storage["energy"] = {
            "version": 1,
            "minor_version": 3,
            "key": "energy",
            "data": {
                "energy_sources": [],
                "device_consumption": [{"stat_consumption": "sensor.fridge_energy"}],
                "device_consumption_water": [],
            },
        }
    assert await async_setup_component(hass, "sensor", {})
    # The page asks the frontend integration what the user dismissed.
    for domain in ("frontend", "energy"):
        assert await async_setup_component(hass, domain, {})
    for meter in _METERS:
        hass.states.async_set(meter, "1", _ENERGY)
    await hass.async_block_till_done()


def _suggested(result: dict[str, Any]) -> list[str]:
    return [s["statisticId"] for s in result["energy_suggestions"]["suggestions"]]


def _dismissed_in_settings(
    hass_storage: dict[str, Any], user: MockUser, dismissed: Any
) -> None:
    """The user's energy frontend data as Settings > Energy saves a dismissal."""
    hass_storage[f"frontend.user_data_{user.id}"] = {
        "version": 1,
        "key": f"frontend.user_data_{user.id}",
        "data": {"energy": {"dismissed_suggestions": dismissed}},
    }


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize("configured", [True, False], ids=["saved", "never_saved"])
async def test_suggestions_are_the_installed_frontends_own(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    hass_admin_user: MockUser,
    component_core_client: HomeAssistantClient,
    configured: bool,
) -> None:
    """A meter not yet in the dashboard is suggested with the slots the
    frontend offers, also before anything was saved, and the read names whose
    dismissals it reflects."""
    await _meters(hass, hass_storage, configured=configured)

    result = await EnergyTools(component_core_client).ha_manage_energy_prefs(
        mode="get", include_suggestions=True
    )

    suggestions = result["energy_suggestions"]
    by_id = {s["statisticId"]: s for s in suggestions["suggestions"]}
    assert ("sensor.fridge_energy" in by_id) is not configured
    assert by_id["sensor.oven_energy"]["tab"] == "electricity"
    assert "device" in by_id["sensor.oven_energy"]["slots"]
    assert suggestions["editors"]["device"]["stat"] == "stat_consumption"
    assert suggestions["dismissed"] == []
    assert suggestions["dismissed_by"] == hass_admin_user.name


@pytest.mark.usefixtures("fresh_card_state")
async def test_meters_the_page_folds_away_are_suggested_too(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    hass_admin_user: MockUser,
    component_core_client: HomeAssistantClient,
) -> None:
    """The page shows the first few of a long list and a button for the rest;
    past a few more it adds one that dismisses them all, which is never used."""
    _dismissed_in_settings(hass_storage, hass_admin_user, ["sensor.oven_energy"])
    await _meters(hass, hass_storage, configured=False)
    more = [f"sensor.meter_{number}_energy" for number in range(8)]
    for meter in more:
        hass.states.async_set(meter, "1", _ENERGY)
    await hass.async_block_till_done()

    result = await EnergyTools(component_core_client).ha_manage_energy_prefs(
        mode="get", include_suggestions=True
    )

    assert set(_suggested(result)) == {*more, *_METERS} - {"sensor.oven_energy"}
    assert result["energy_suggestions"]["dismissed"] == ["sensor.oven_energy"]
    stored = (await async_user_store(hass, hass_admin_user.id)).data
    assert stored == {"energy": {"dismissed_suggestions": ["sensor.oven_energy"]}}


async def test_suggestions_without_the_component_say_it_is_needed(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    core_client: HomeAssistantClient,
) -> None:
    """The read still answers, with a warning naming the component."""
    await _meters(hass, hass_storage)

    result = await EnergyTools(core_client).ha_manage_energy_prefs(
        mode="get", include_suggestions=True
    )

    assert result["config"]["device_consumption"]
    assert result["energy_suggestions"]["status"] == "unavailable"
    assert any(COMPONENT_VIA_MARKETPLACE in w for w in result["warnings"])


@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize(
    ("dismissed", "listed"),
    [
        (["sensor.oven_energy"], ["sensor.oven_energy"]),
        (["sensor.fridge_energy"], []),
        (None, []),
    ],
    ids=["dismissed", "dismissed_then_configured", "null"],
)
async def test_meters_dismissed_in_settings_are_listed_apart_and_kept(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    hass_admin_user: MockUser,
    component_core_client: HomeAssistantClient,
    dismissed: Any,
    listed: list[str],
) -> None:
    """A meter dismissed in Settings > Energy is listed as dismissed, not
    suggested; one dismissed and since added to the dashboard is listed
    nowhere, and a null list reads as empty, as the panel shows them. The read
    leaves the stored list as it is."""
    _dismissed_in_settings(hass_storage, hass_admin_user, dismissed)
    await _meters(hass, hass_storage)

    result = await EnergyTools(component_core_client).ha_manage_energy_prefs(
        mode="get", include_suggestions=True
    )

    assert result["energy_suggestions"]["dismissed"] == listed
    assert not set(listed) & set(_suggested(result))
    stored = (await async_user_store(hass, hass_admin_user.id)).data
    assert stored == {"energy": {"dismissed_suggestions": dismissed}}


@pytest.mark.usefixtures("fresh_card_state")
async def test_a_power_sensor_built_from_a_meter_does_not_hide_it(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    component_core_client: HomeAssistantClient,
) -> None:
    """A configured device power sensor whose state names a meter as its
    source (a derivative helper) leaves that meter suggested, as Settings >
    Energy shows it: the panel hands the frontend only its meters' states."""
    hass_storage["energy"] = {
        "version": 1,
        "minor_version": 3,
        "key": "energy",
        "data": {
            "energy_sources": [],
            "device_consumption": [
                {
                    "stat_consumption": "sensor.fridge_energy",
                    "stat_rate": "sensor.oven_power",
                }
            ],
            "device_consumption_water": [],
        },
    }
    await _meters(hass, hass_storage, configured=False)
    hass.states.async_set(
        "sensor.oven_power",
        "1",
        {
            "device_class": "power",
            "unit_of_measurement": "kW",
            "source": "sensor.oven_energy",
        },
    )

    result = await EnergyTools(component_core_client).ha_manage_energy_prefs(
        mode="get", include_suggestions=True
    )

    assert "sensor.oven_energy" in _suggested(result)


@pytest.mark.usefixtures("fresh_card_state")
async def test_a_refused_suggestion_is_the_tools_error(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A component that fails is not answered as success without the meters."""
    await _meters(hass, hass_storage)
    monkeypatch.setattr(cd, "async_get_definitions", AsyncMock(return_value=None))

    with pytest.raises(ToolError, match="Timeout") as raised:
        await EnergyTools(component_core_client).ha_manage_energy_prefs(
            mode="get", include_suggestions=True
        )

    assert COMPONENT_VIA_MARKETPLACE not in str(raised.value)


@pytest.mark.usefixtures("fresh_card_state")
async def test_a_timed_out_read_leaves_the_users_frontend_data_loading(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    hass_admin_user: MockUser,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A suggestions read that times out while the browser is loading the same
    user's frontend data stops waiting without cancelling that load: the
    browser's load finishes and later reads of the user's data work."""
    await _meters(hass, hass_storage)
    assert await cd.async_get_definitions(hass) is not None
    release = asyncio.Event()
    load = UserStore.async_load

    async def held_load(store: UserStore) -> None:
        await release.wait()
        await load(store)

    monkeypatch.setattr(UserStore, "async_load", held_load)
    monkeypatch.setattr(cd, "CARD_WORK_SECONDS", 0.5)
    browser = hass.async_create_task(async_user_store(hass, hass_admin_user.id))

    try:
        with pytest.raises(ToolError, match="Timeout"):
            await EnergyTools(component_core_client).ha_manage_energy_prefs(
                mode="get", include_suggestions=True
            )
    finally:
        release.set()
        loaded = await browser

    assert loaded.data == {}
    assert (await async_user_store(hass, hass_admin_user.id)).data == {}


@pytest.mark.usefixtures("fresh_card_state")
async def test_a_frontend_without_the_energy_page_says_so(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the suggestions the preferences remain."""
    await _meters(hass, hass_storage)
    monkeypatch.setattr(energy_suggestions, "SOURCE", "src/panels/gone.ts")

    result = await EnergyTools(component_core_client).ha_manage_energy_prefs(
        mode="get", include_suggestions=True
    )

    assert result["config"]["device_consumption"]
    assert "has no src/panels/gone.ts module" in " ".join(result["warnings"])
