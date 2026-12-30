"""What keeps QuickJS runtimes between calls, and when it gives them back.

A page of the frontend and the custom cards' sandboxes take seconds to make and
up to hundreds of megabytes. Each is kept for the next call, and closed once no
call has used it for a while, too many are kept or a config entry unloads
(#3575).
"""

from __future__ import annotations

import logging
import math
import threading
import time
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
# How long after its last use a holder keeps its runtimes; a dashboard edit can
# ask for another time.
HOLD_SECONDS = 300
# How many holders keep runtimes at once (the dashboard page and the card
# sandboxes are one): enough for an agent that edits a dashboard and searches,
# describes a card and reads the overview in between.
MAX_KEPT = 4
_CHECK_INTERVAL = timedelta(minutes=1)
_TIMER = "ha_mcp_tools_quickjs_idle"
_HOLDERS_LOCK = threading.Lock()
live_holders: weakref.WeakSet[RuntimeHolder] = weakref.WeakSet()
# Replaced by the tests, which do not wait that long.
clock: Callable[[], float] = time.monotonic


class RuntimeHolder(ABC):
    """Keeps runtimes that its next use makes again."""

    def __init__(self) -> None:
        """Called last: the idle check reads the holder from then on."""
        self._lock = threading.Lock()
        self._until = 0.0
        with _HOLDERS_LOCK:
            live_holders.add(self)

    @property
    def due(self) -> float:
        """When its runtimes are closed, by ``clock``."""
        return self._until

    @property
    @abstractmethod
    def keeps_runtimes(self) -> bool:
        """Whether there is anything to close."""

    @abstractmethod
    def _close_runtimes(self) -> None:
        """Close what is kept; the caller holds ``_lock``."""

    @contextmanager
    def _using(
        self, timeout: float = -1, hold_seconds: float | None = None
    ) -> Iterator[None]:
        """One use at a time: wait up to ``timeout`` seconds for the turn (by
        default for as long as it takes), else ``TimeoutError``. From its end
        the runtimes are kept for ``hold_seconds``, or for ``HOLD_SECONDS`` and
        no shorter than an earlier use asked for."""
        if not self._lock.acquire(timeout=timeout):
            raise TimeoutError
        try:
            yield
        finally:
            if hold_seconds is not None:
                self._until = clock() + hold_seconds
            else:
                self._until = max(self._until, clock() + HOLD_SECONDS)
            self._lock.release()

    def _make_room(self) -> None:
        """Before this holder makes its first runtime: have at most
        ``MAX_KEPT - 1`` others keep some. One in use is passed over."""
        if self.keeps_runtimes:
            return
        kept = _keeping()
        excess = len(kept) - MAX_KEPT + 1
        for holder in kept:
            if excess <= 0:
                return
            excess -= holder.release()

    def release(self, due_by: float = math.inf) -> bool:
        """Close the runtimes; False when a call is using them, which can take
        many seconds (a later check closes them), or when they are to be kept
        past ``due_by``: a call may just have ended."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._until > due_by:
                return False
            self._close_runtimes()
            self._until = 0.0
        finally:
            self._lock.release()
        _LOGGER.debug("Closed the QuickJS runtimes of %s", type(self).__name__)
        return True


def _keeping() -> list[RuntimeHolder]:
    """The holders that keep runtimes, the first one due first."""
    with _HOLDERS_LOCK:
        holders = list(live_holders)
    return sorted((h for h in holders if h.keeps_runtimes), key=lambda h: h.due)


def _release_due() -> None:
    now = clock()
    for holder in _keeping():
        holder.release(due_by=now)


def _release_all() -> None:
    for holder in _keeping():
        holder.release()


async def async_release_runtimes(hass: HomeAssistant) -> None:
    """Close every runtime no call is using, as an entry unloads."""
    await hass.async_add_executor_job(_release_all)


def async_schedule_idle_release(hass: HomeAssistant) -> None:
    """Start the check that closes idle runtimes, once per Home Assistant. It
    outlives an entry's unload, which leaves the runtimes in use to it."""
    from homeassistant.helpers.event import async_track_time_interval

    if hass.data.get(_TIMER):
        return
    hass.data[_TIMER] = True

    async def check(_now: datetime) -> None:
        await hass.async_add_executor_job(_release_due)

    async_track_time_interval(
        hass,
        check,
        _CHECK_INTERVAL,
        name="ha_mcp_tools idle QuickJS runtimes",
        cancel_on_shutdown=True,
    )
