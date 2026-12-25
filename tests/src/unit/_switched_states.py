"""Devices on a real ``hass``, each the entity below one of Core's own
integrations (``Light`` and ``_DEVICES``).

The entities subclass that integration's entity class and are added through
``setup_test_component_platform``, so every call goes through Core's services
and their validation. ``calls`` keeps
what each device received. A device follows the call by default; ``behaviour``
makes one ``stay`` as it is, settle ``on`` or ``off`` whatever was asked, be
``remove``d, ``fail_once`` before it follows, ``time_out`` without a word,
``fail_late`` (after the 0.2 s that an intent waits), ``follow_late``, or
follow and then fail the call (``fail_after``). Core hands no call to an
unavailable entity, so an unavailable device does its ``on``, ``off`` or
``remove`` when Core fires a call naming it: it comes back, or goes away,
while the call is out.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.cover import CoverEntity
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.humidifier import HumidifierEntity
from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.components.lock import LockEntity
from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.components.number import NumberEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.vacuum import (
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    EVENT_CALL_SERVICE,
    EVENT_STATE_CHANGED,
    UnitOfTemperature,
)
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.group import IntegrationSpecificGroup
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import setup_test_component_platform

UNAVAILABLE = "unavailable"
# A lock or player reaches its end state this long after its intermediate one:
# long enough that a reply cut short at the intermediate state would show it.
SECOND_PHASE_S = 0.05


@dataclass(frozen=True)
class Received:
    """One command a device received from Core's integration."""

    entity_id: str
    command: str
    data: dict[str, Any]


class Devices:
    """The devices of one test, by entity id."""

    def __init__(self) -> None:
        self.calls: list[Received] = []
        self.behaviour: dict[str, str] = {}
        # Runs as each device receives a command, to observe Core at that moment.
        self.on_call: Callable[[], object] | None = None
        self.by_id: dict[str, _Device] = {}

    def targets(self) -> list[str]:
        """The entity id of every command received, in order."""
        return [call.entity_id for call in self.calls]

    @callback
    def heard(self, event: Event[Any]) -> None:
        """Apply ``on``/``off``/``remove`` to an unavailable device a call names."""
        raw = event.data["service_data"].get(ATTR_ENTITY_ID) or []
        named = raw.split(",") if isinstance(raw, str) else list(raw)
        for entity_id in (name.strip() for name in named):
            device = self.by_id.get(entity_id)
            if (
                device is not None
                and not device.available
                and self.behaviour.get(entity_id) in ("on", "off", "remove")
            ):
                device.hass.async_create_task(device.settle(lambda: None))


class _Device(Entity):
    _attr_should_poll = False

    def __init__(self, devices: Devices, entity_id: str, state: str) -> None:
        self.entity_id = entity_id
        self._attr_unique_id = entity_id
        self._attr_available = state != UNAVAILABLE
        self.devices = devices
        devices.by_id[entity_id] = self

    def to_off(self) -> None:
        """Settle off; only a device with an on/off state has one."""

    def to_on(self) -> None:
        """Settle on; only a device with an on/off state has one."""

    async def receive(
        self, command: str, data: dict[str, Any], follow: Callable[[], None]
    ) -> None:
        self.devices.calls.append(Received(self.entity_id, command, data))
        if self.devices.on_call is not None:
            self.devices.on_call()
        # The device answers after a round trip, not inside the call itself.
        await asyncio.sleep(0)
        await self.settle(follow)

    async def settle(self, follow: Callable[[], None]) -> None:
        how = self.devices.behaviour.get(self.entity_id, "follow")
        if how == "fail_once":
            self.devices.behaviour[self.entity_id] = "follow"
            raise HomeAssistantError(f"{self.entity_id} did not answer")
        if how == "stay":
            return
        if how == "time_out":
            raise TimeoutError
        if how == "follow_late":
            await asyncio.sleep(SECOND_PHASE_S)
        if how == "fail_late":
            await asyncio.sleep(0.3)
            raise HomeAssistantError(f"{self.entity_id} gave up")
        if how == "remove":
            # Gone for good: a registered entity would otherwise leave a
            # restored ``unavailable`` state behind.
            await self.async_remove(force_remove=True)
            return
        self._attr_available = True
        if how == "off":
            self.to_off()
        elif how == "on":
            self.to_on()
        else:
            follow()
        self.async_write_ha_state()
        if how == "fail_after":
            raise HomeAssistantError(f"{self.entity_id} answered too late")


class Light(_Device, LightEntity):
    _attr_color_mode = ColorMode.BRIGHTNESS

    def __init__(
        self,
        devices: Devices,
        entity_id: str,
        state: str,
        members: list[str] | None,
        integration_group: bool = False,
    ) -> None:
        super().__init__(devices, entity_id, state)
        self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        self._attr_is_on = state == "on"
        self._attr_brightness = 255
        if members is not None and integration_group:
            # As Core's MQTT, ZHA and Hue groups keep their members: by unique id.
            self.group = IntegrationSpecificGroup(self, members)
        elif members is not None:
            # A group light, as Core's group lights report their members.
            self._attr_extra_state_attributes = {ATTR_ENTITY_ID: members}

    def to_off(self) -> None:
        self._attr_is_on = False

    def to_on(self) -> None:
        self._attr_is_on = True

    async def async_turn_on(self, **kwargs: Any) -> None:
        def follow() -> None:
            self._attr_is_on = True
            self._attr_brightness = kwargs.get("brightness", self._attr_brightness)

        await self.receive("turn_on", kwargs, follow)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.receive("turn_off", kwargs, self.to_off)


class _OnOff(_Device):
    """A device whose state is on or off."""

    _attr_is_on: bool | None

    def __init__(self, devices: Devices, entity_id: str, state: str) -> None:
        super().__init__(devices, entity_id, state)
        self._attr_is_on = state == "on"

    def to_off(self) -> None:
        self._attr_is_on = False

    def to_on(self) -> None:
        self._attr_is_on = True


class Switch(_OnOff, SwitchEntity):
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.receive("turn_on", kwargs, self.to_on)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.receive("turn_off", kwargs, self.to_off)


class Cover(_Device, CoverEntity):
    def __init__(self, devices: Devices, entity_id: str, state: str) -> None:
        super().__init__(devices, entity_id, state)
        self._attr_is_closed = state == "closed"

    async def async_open_cover(self, **kwargs: Any) -> None:
        def follow() -> None:
            self._attr_is_closed = False

        await self.receive("open_cover", kwargs, follow)

    async def async_close_cover(self, **kwargs: Any) -> None:
        def follow() -> None:
            self._attr_is_closed = True

        await self.receive("close_cover", kwargs, follow)


class Number(_Device, NumberEntity):
    def __init__(self, devices: Devices, entity_id: str, state: str) -> None:
        super().__init__(devices, entity_id, state)
        self._attr_native_value = None if state == UNAVAILABLE else float(state)

    async def async_set_native_value(self, value: float) -> None:
        def follow() -> None:
            self._attr_native_value = value

        await self.receive("set_value", {"value": value}, follow)


class Lock(_Device, LockEntity):
    """Passes through ``locking`` and reports ``locked`` a moment later."""

    def __init__(self, devices: Devices, entity_id: str, state: str) -> None:
        super().__init__(devices, entity_id, state)
        self._attr_is_locked = state == "locked"

    async def _locked(self) -> None:
        await asyncio.sleep(SECOND_PHASE_S)
        self._attr_is_locking = False
        self._attr_is_locked = True
        self.async_write_ha_state()

    async def async_lock(self, **kwargs: Any) -> None:
        def follow() -> None:
            self._attr_is_locking = True
            self.hass.async_create_task(self._locked())

        await self.receive("lock", kwargs, follow)


class Climate(_Device, ClimateEntity):
    """A thermostat in one HVAC mode, its target starting at 19 °C."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_ON
    )

    def __init__(self, devices: Devices, entity_id: str, state: str) -> None:
        super().__init__(devices, entity_id, state)
        self._attr_hvac_modes = [HVACMode(state)]
        self._attr_hvac_mode = HVACMode(state)
        self._attr_native_target_temperature = 19.0

    async def async_set_temperature(self, **kwargs: Any) -> None:
        def follow() -> None:
            self._attr_native_target_temperature = kwargs[ATTR_TEMPERATURE]

        await self.receive("set_temperature", kwargs, follow)

    async def async_turn_on(self) -> None:
        await self.receive("turn_on", {}, lambda: None)


class Humidifier(_OnOff, HumidifierEntity):
    """A humidifier that goes up to 60 %."""

    _attr_max_humidity = 60

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.receive("turn_on", kwargs, self.to_on)

    async def async_set_humidity(self, humidity: int) -> None:
        def follow() -> None:
            self._attr_target_humidity = humidity

        await self.receive("set_humidity", {"humidity": humidity}, follow)


class StreamingCamera(_Device, Camera):
    """Streaming until it is turned off, which leaves it idle."""

    _attr_supported_features = CameraEntityFeature.ON_OFF

    def __init__(self, devices: Devices, entity_id: str, state: str) -> None:
        Camera.__init__(self)
        super().__init__(devices, entity_id, state)
        self._attr_is_on = self._attr_is_streaming = state == "streaming"

    async def _switch(self, command: str, on: bool) -> None:
        def follow() -> None:
            self._attr_is_on = self._attr_is_streaming = on

        await self.receive(command, {}, follow)

    async def async_turn_on(self) -> None:
        await self._switch("turn_on", True)

    async def async_turn_off(self) -> None:
        await self._switch("turn_off", False)


class Vacuum(_Device, StateVacuumEntity):
    """A docked vacuum that can be sent to a room."""

    _attr_supported_features = (
        VacuumEntityFeature.STATE | VacuumEntityFeature.CLEAN_AREA
    )
    _attr_activity = VacuumActivity.DOCKED

    async def async_clean_segments(self, segment_ids: list[str], **kwargs: Any) -> None:
        await self.receive("clean_segments", {"segment_ids": segment_ids}, lambda: None)


class MediaPlayer(_Device, MediaPlayerEntity):
    """Reports a position tick while still playing, then ``paused``. A volume
    step only sends the volume, and the report comes after the call, as with
    Core's cast players."""

    _attr_supported_features = (
        MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.VOLUME_STEP
    )

    def __init__(self, devices: Devices, entity_id: str, state: str) -> None:
        super().__init__(devices, entity_id, state)
        self._attr_state = MediaPlayerState(state)
        self._attr_media_position = 0
        self._attr_media_position_updated_at = dt_util.utcnow()

    async def async_volume_up(self) -> None:
        def follow() -> None:
            self._attr_volume_level = 0.6

        self.devices.calls.append(Received(self.entity_id, "volume_up", {}))
        self.hass.async_create_task(self._report_later(follow))

    async def _report_later(self, follow: Callable[[], None]) -> None:
        await asyncio.sleep(SECOND_PHASE_S)
        await self.settle(follow)

    async def _paused(self) -> None:
        await asyncio.sleep(SECOND_PHASE_S)
        self._attr_state = MediaPlayerState.PAUSED
        self.async_write_ha_state()

    async def async_media_play(self) -> None:
        def follow() -> None:
            self._attr_state = MediaPlayerState.PLAYING

        await self.receive("media_play", {}, follow)

    async def async_media_pause(self) -> None:
        def follow() -> None:
            self._attr_media_position = 5
            self._attr_media_position_updated_at = dt_util.utcnow()
            self.hass.async_create_task(self._paused())

        await self.receive("media_pause", {}, follow)


_DEVICES: dict[str, type[_Device]] = {
    "camera": StreamingCamera,
    "cover": Cover,
    "switch": Switch,
    "number": Number,
    "lock": Lock,
    "climate": Climate,
    "humidifier": Humidifier,
    "media_player": MediaPlayer,
    "vacuum": Vacuum,
}


RANG = "rang"


async def set_up_ringing_automation(hass: HomeAssistant) -> str:
    """A Core automation that fires ``RANG`` when triggered; its entity id."""
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "id": "ring",
                "alias": "Ring",
                "triggers": {"trigger": "event", "event_type": "never_fired"},
                "actions": {"event": RANG},
            }
        },
    )
    await hass.async_block_till_done()
    return "automation.ring"


async def set_up_devices(
    hass: HomeAssistant,
    states: dict[str, str],
    members: dict[str, list[str]] | None = None,
    integration_groups: bool = False,
) -> Devices:
    """One device per entity id in its starting state (``unavailable`` for one
    Core cannot reach), with Core's integration set up for each domain.

    A light in ``members`` is a group light listing those members, with
    ``integration_groups`` through Core's group helper.
    """
    devices = Devices()
    by_domain: dict[str, list[Entity]] = {}
    for entity_id, state in states.items():
        domain = entity_id.split(".", 1)[0]
        device: _Device
        if domain == "light":
            device = Light(
                devices,
                entity_id,
                state,
                (members or {}).get(entity_id),
                integration_groups,
            )
        else:
            device = _DEVICES[domain](devices, entity_id, state)
        by_domain.setdefault(domain, []).append(device)
    for domain, entities in by_domain.items():
        setup_test_component_platform(hass, domain, entities)
        assert await async_setup_component(hass, domain, {domain: {"platform": "test"}})
    await hass.async_block_till_done()
    hass.bus.async_listen(EVENT_CALL_SERVICE, devices.heard)
    return devices


async def set_up_exposed(hass: HomeAssistant, states: dict[str, str]) -> Devices:
    """``set_up_devices``, each device exposed to Assist."""
    devices = await set_up_devices(hass, states)
    for entity_id in states:
        async_expose_entity(hass, "conversation", entity_id, True)
    return devices


async def set_up_call_action(hass: HomeAssistant) -> None:
    """Core's ``homeassistant__call_action`` tool, which the component calls. A
    real installation has it: the component's manifest depends on ``llm``, and
    Core sets ``homeassistant`` up first."""
    for domain in ("homeassistant", "llm"):
        assert await async_setup_component(hass, domain, {})


async def set_up_assist(hass: HomeAssistant) -> None:
    await set_up_call_action(hass)
    for domain in ("intent", "conversation"):
        assert await async_setup_component(hass, domain, {})


def recording_service(
    hass: HomeAssistant, domain: str, service: str
) -> list[ServiceCall]:
    """Register a service that does nothing; return the calls it receives.

    For a test's own domain: a Core entity integration's service is never
    registered here, its entities come from ``set_up_devices``.
    """
    calls: list[ServiceCall] = []

    async def _handler(call: ServiceCall) -> ServiceResponse:
        calls.append(call)
        return None

    hass.services.async_register(domain, service, _handler)
    return calls


def listeners_at_call(hass: HomeAssistant, devices: Devices) -> list[int]:
    """How many ``state_changed`` listeners were on the bus at each command."""
    seen: list[int] = []
    devices.on_call = lambda: seen.append(
        hass.bus.async_listeners().get(EVENT_STATE_CHANGED, 0)
    )
    return seen
