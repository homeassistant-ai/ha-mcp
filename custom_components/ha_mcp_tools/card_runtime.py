"""Optional, compatible QuickJS dependency for dashboard advice only."""

from __future__ import annotations

import importlib.util
import logging
import sys
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from importlib import metadata
from pathlib import Path
from typing import Any

from .runtime_holders import async_schedule_idle_release

_LOGGER = logging.getLogger(__name__)
# Function's private executor/context contract is tested against this wrapper.
# Renovate moves this pin and the dev group's together (renovate.json).
# renovate: datasource=pypi depName=quickjs-ng
QUICKJS_VERSION = "0.17.0.1"
QUICKJS_REQUIREMENT = f"quickjs-ng=={QUICKJS_VERSION}"
_STOP_LISTENER = "ha_mcp_tools_quickjs_stop"
# Each live runtime's own thread; all of them end with Core.
live_threads: weakref.WeakSet[ThreadPoolExecutor] = weakref.WeakSet()
# QuickJS crashes the process when memory runs out just as it starts to compile
# a function (#3568; 0.18 too). A runtime therefore compiles a card file only
# with room for it, and its limit is this much above what its cards may use, as a
# card can compile code itself.
SPARE_MEMORY = 16 * 1024 * 1024


def compiled_size(source: bytes) -> int:
    """More than a card file takes once compiled: large ones took up to 5.5
    times their size, small ones up to half a megabyte."""
    return 6 * len(source) + 1024 * 1024


def _provider_state() -> str:
    """Never replace another provider or violate another installed package's
    needs; a quickjs-ng at another version moves to this pin."""
    versions = {}
    for name in ("quickjs", "quickjs-ng"):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            # Fresh HA normally has neither provider; only record installed ones.
            pass
    if "quickjs" in versions:
        raise ValueError("the quickjs package already owns the quickjs module")
    _check_consumers()
    if "quickjs-ng" in versions:
        # Every installed package that requires quickjs-ng accepts this pin
        # (checked above), so an older pin of this component is replaced.
        return "ready" if versions["quickjs-ng"] == QUICKJS_VERSION else "missing"
    if importlib.util.find_spec("quickjs") is not None:
        raise ValueError("an unmanaged quickjs module is already present")
    return "missing"


def _check_consumers() -> None:
    from ._bundled.packaging.requirements import Requirement
    from ._bundled.packaging.utils import canonicalize_name

    for dist in metadata.distributions():
        for raw in dist.requires or []:
            requirement = Requirement(raw)
            if requirement.marker and not requirement.marker.evaluate():
                continue
            name = canonicalize_name(requirement.name)
            if name == "quickjs" or (
                name == "quickjs-ng" and QUICKJS_VERSION not in requirement.specifier
            ):
                raise ValueError(
                    "another installed package requires a different QuickJS provider"
                )


def _check_core_constraints() -> None:
    """Honor Core's constraints even when the package is already installed."""
    import homeassistant

    from ._bundled.packaging.requirements import Requirement
    from ._bundled.packaging.utils import canonicalize_name

    constraints = Path(homeassistant.__file__).parent / "package_constraints.txt"
    for line in constraints.read_text(encoding="utf-8").splitlines():
        if not line.strip().lower().startswith("quickjs"):
            continue
        requirement = Requirement(line.split("#", 1)[0].strip())
        if requirement.marker and not requirement.marker.evaluate():
            continue
        if (
            canonicalize_name(requirement.name) == "quickjs"
            or QUICKJS_VERSION not in requirement.specifier
        ):
            raise ValueError("Home Assistant requires a different QuickJS provider")


async def async_ensure_runtime(hass: Any) -> None:
    """Install QuickJS on first use, or raise why it cannot be used."""
    from homeassistant.requirements import (
        RequirementsNotFound,
        async_process_requirements,
    )

    await hass.async_add_executor_job(_check_core_constraints)
    state = await hass.async_add_executor_job(_provider_state)
    if state == "missing" and not hass.config.skip_pip:
        # HA owns pip locking, installation location and Core constraints.
        await async_process_requirements(
            hass,
            "ha_mcp_tools_dashboard_cards",
            [QUICKJS_REQUIREMENT],
            is_built_in=False,
        )
        state = await hass.async_add_executor_job(_provider_state)
    if state != "ready":
        if hass.config.skip_pip:
            _LOGGER.warning("QuickJS is missing and pip installation is disabled")
        raise RequirementsNotFound("ha_mcp_tools", [QUICKJS_REQUIREMENT])
    _stop_threads_with_core(hass)
    async_schedule_idle_release(hass)


def _stop_threads_with_core(hass: Any) -> None:
    """End the QuickJS threads when Core stops: its exit waits up to ten
    seconds for threads that are still alive, idle ones included (#3569)."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from homeassistant.core import Event, callback

    if hass.data.get(_STOP_LISTENER):
        return
    hass.data[_STOP_LISTENER] = True

    @callback
    def stop(_event: Event) -> None:
        threads = list(live_threads)
        # quickjs-ng 0.17 starts a shared one on import; 0.18 has none.
        function = getattr(sys.modules.get("quickjs"), "Function", None)
        if shared := getattr(function, "_threadpool", None):
            threads.append(shared)
        for thread in threads:
            thread.shutdown(wait=False)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)


class JsRuntime:
    """One QuickJS function and its context, used only on the thread that
    created them (the dashboard page and each describe sandbox)."""

    def __init__(self, name: str, source: str) -> None:
        import quickjs

        self.engine = quickjs.Function(name, source, own_executor=True)
        live_threads.add(self.engine._threadpool)

    def close(self) -> None:
        """Dispose native objects on their creating thread."""
        try:
            disposed = self.engine._threadpool.submit(self._dispose)
        except RuntimeError:  # Core stopped, and the thread with it
            return
        disposed.result()
        self.engine._threadpool.shutdown(wait=True)

    def _dispose(self) -> None:
        del self.engine._f
        del self.engine._context

    def _js(self, *args: Any) -> Any:
        # run_gc=False skips Context.gc() (gc.collect() and JS_RunGC() under the GIL) (#2744).
        return self.engine(*args, run_gc=False)

    def _context_call(self, method: str, *args: Any) -> Any:
        # The tested quickjs-ng wrapper dispatches Function calls, but its context methods
        # run on the caller. Use the SAME executor that created its runtime.
        return self.engine._threadpool.submit(
            getattr(self.engine, method), *args
        ).result()

    @property
    def memory(self) -> int:
        """The bytes this runtime uses."""
        return int(self._context_call("memory").get("memory_used_size", 0))

    @property
    def allocated(self) -> int:
        """The bytes its memory limit counts, what is not collected yet
        included. QuickJS walks the whole heap for it."""
        return int(self._context_call("memory")["malloc_size"])

    def _module(self, source: str) -> int:
        """Evaluate an ES module; the number ``_module_outcome`` reads its
        outcome by. Its evaluation promise stays a JS value on the runtime's
        thread, and each module keeps its own record, so a late rejection is
        its own."""
        self.engine._threadpool.submit(self._start_module, source).result()
        # The source's own ``track`` and ``module`` ops: an ``eval`` here would
        # compile code after the file took its memory.
        return int(self._js("track", None)["value"])

    def _start_module(self, source: str) -> None:
        context = self.engine._context
        context.set("__module", context.module(source))

    def _module_outcome(self, number: int) -> tuple[str, str | None]:
        """Whether module ``number`` is ``pending``, ``fulfilled`` or
        ``rejected`` (with its error) once its jobs ran."""
        record = self._js("module", number)["value"]
        return str(record["state"]), record["error"]

    def _settle_step(self) -> None:
        """Called before each step of ``_settle``; a subclass may bound it."""

    def _load_wanted(self) -> bool:
        """Load what the page asked for once its promises ran; whether it asked
        for anything."""
        return False

    def _settle(
        self, seconds: float, jobs: int, timer_rounds: int | None = None
    ) -> None:
        """Run the queued promises, load the files they asked for
        (``_load_wanted``), then run the timers (the source's ``pump`` op), until
        none are left, ``seconds`` pass, ``jobs`` promises ran or the
        timers were run ``timer_rounds`` times."""
        deadline = time.monotonic() + seconds
        ran = rounds = 0
        while ran < jobs and time.monotonic() < deadline:
            self._settle_step()
            if self._context_call("execute_pending_job"):
                ran += 1
                continue
            if self._load_wanted():
                continue
            if timer_rounds is not None and rounds >= timer_rounds:
                return
            if not self._js("pump", None).get("value"):
                return
            rounds += 1
