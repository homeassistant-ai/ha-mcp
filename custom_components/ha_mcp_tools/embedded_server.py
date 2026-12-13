"""Run the ha-mcp FastMCP server in-process inside Home Assistant (issue #1527).

The :class:`EmbeddedServerManager` owns the full lifecycle of the in-process
ha-mcp server:

* loads the server shipped with the component,
* hands the server the administrator's long-lived token it uses to reach HA
  core over loopback (REST + WebSocket),
* runs the server on a dedicated thread with its own asyncio loop — uvicorn
  skips signal capture off the main thread and a heavy tool can never stall HA's
  event loop — and
* tears the thread down cleanly, and on entry removal deletes the account and
  token an older release provisioned (never the administrator's own).

Server-package imports happen **inside the worker thread** after its required
non-secret environment is staged, so this module never pulls in ``ha_mcp`` or runs
before the connection is in place. The loopback URL and the admin token are handed
to ha-mcp **in memory** via ``ha_mcp.config.set_embedded_connection`` — never
through ``os.environ`` — so the admin token can never be read from the shared HA
process environment. ``ha_mcp`` module-level imports are therefore forbidden here.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from contextlib import suppress
from importlib.metadata import Distribution, PackageNotFoundError
from types import ModuleType
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant

from . import _bundled
from ._bundled.packaging.version import InvalidVersion, Version
from .bundled_server import (
    BundleStorageError,
    CoreAliasProbeError,
    LoadedVersionMismatch,
    bundled_module,
    embedded_sdk_log_level,
    prepare_server,
    private_distribution,
    server_module,
    verify_private_modules,
    verify_shared_distribution,
)
from .const import (
    DATA_SECRET_PATH,
    DEFAULT_BIND_HOST,
    DEFAULT_ENABLE_LLM_API,
    DEFAULT_LOOPBACK_URL,
    DEFAULT_SERVER_PORT,
    DOMAIN,
    MIN_EMBEDDED_HOME_ASSISTANT_VERSION,
    OPT_BIND_HOST,
    OPT_ENABLE_LLM_API,
    OPT_SERVER_PORT,
    OPT_SERVER_URL,
    SERVER_CONFIG_SUBDIR,
    SERVER_KEEPALIVE_SECONDS,
)
from .dependency_diagnostics import (
    DependencyViolation,
    PinningIntegration,
    audit_dependency_graph,
    describe_dependency_failure,
    find_pinning_integrations,
    requirement_forces_conflict,
    restart_resolves_conflict,
    root_import_failure,
)
from .embedded_listen import (
    DirectListener,
    LoopbackProbe,
    default_host_origin_guard_off,
)
from .embedded_read_only import load_runtime_config
from .embedded_worker_teardown import (
    shutdown_server_resources_bounded,
    teardown_worker_loop,
)
from .loopback_url import derive_loopback_url
from .native_bundle import NativeCacheBusy
from .server_credentials import (
    CredentialNeeded,
    async_release_credentials,
    async_server_access_token,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# Readiness probe: fail the bring-up only when there is no observable startup
# progress (no new modules landing in sys.modules, no phase advance) for this
# long. The previous flat 90s deadline assumed real hardware imports the
# server tree in seconds — issue #1904 (HA Green) showed a cold import alone
# can take minutes there, and killing the still-importing worker at the
# deadline is what created the orphaned-thread/port-collision cascade: the
# worker cannot be joined mid-import, lingered as a zombie, and later bound
# the port out from under the retry. The module count is process-wide (see
# _progress_signature), so a wedged worker trips the stall budget on a quiet
# instance and the absolute cap below at the latest.
READY_STALL_TIMEOUT_SECONDS = 90.0
# Absolute ceiling on one bring-up regardless of apparent progress, matching
# the HAOS e2e lane's own 600s readiness deadline.
READY_TOTAL_CAP_SECONDS = 600.0
READY_POLL_INTERVAL_SECONDS = 0.5

# How long to wait for the worker thread to exit on stop before giving up and
# leaking it rather than blocking HA shutdown.
_STOP_JOIN_TIMEOUT_SECONDS = 10.0

_FailureKind = Literal["package", "dependency", "storage", "restart", "start", "token"]


class EmbeddedServerError(Exception):
    """Raised when the in-process ha-mcp server could not be loaded or started.

    ``kind`` classifies the failure so the caller can file the matching repair:

    - ``"package"``: the bundled files are damaged or incomplete (redownload).
    - ``"dependency"``: a package shared with Home Assistant conflicts.
    - ``"storage"``: the bundle has nowhere to unpack on this host.
    - ``"restart"``: a restart loads what is installed (a stale loaded module,
      a component updated under a running Core, or a started server that
      answers no request, #3335).
    - ``"token"``: no usable Home Assistant credential; the message is the
      reason's translation key.
    - ``"start"``: everything else (thread crash, readiness timeout).
    """

    def __init__(self, message: str, *, kind: _FailureKind = "start") -> None:
        """Store the message and the failure ``kind``."""
        super().__init__(message)
        self.kind = kind


def _worker_startup_failure(exc: BaseException) -> EmbeddedServerError:
    """Return the bring-up error to surface for a worker-thread crash ``exc``.

    An :class:`EmbeddedServerError` composed inside the worker — the dependency
    diagnosis, the SystemExit unwrap, the sentinel-connection refusal — is
    surfaced verbatim: it already carries both its message and its failure
    ``kind``, and re-wrapping it is what left the caller logging
    "failed to start: HA-MCP in-process server failed to start: ...".
    """
    if isinstance(exc, EmbeddedServerError):
        return exc
    failure = EmbeddedServerError(f"the worker thread crashed: {exc}")
    # Chained here rather than with ``raise ... from``: the caller raises this
    # object as-is, and the branch above must not chain an error to itself.
    failure.__cause__ = exc
    return failure


def _install_log_filters() -> None:
    """Install the SDK log-noise filters; a failure costs only log noise."""
    install = server_module("log_filters").install_sdk_log_filters
    try:
        install()
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning(
            "Could not install MCP SDK log-noise filters; continuing without them: %s",
            err,
        )


class EmbeddedServerManager:
    """Manage the lifecycle of the in-process ha-mcp server for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Bind the manager to its Home Assistant instance and config entry."""
        self._hass = hass
        self._entry = entry
        self._hass_config_dir = hass.config.config_dir

        options = entry.options
        self._port: int = int(options.get(OPT_SERVER_PORT, DEFAULT_SERVER_PORT))
        self._bind_host: str = str(options.get(OPT_BIND_HOST, DEFAULT_BIND_HOST))
        # An explicit server_url override wins verbatim (the operator manages
        # scheme/verification themselves via the settings UI). A stored value
        # equal to DEFAULT_LOOPBACK_URL is treated as no-override: the options
        # form used to pre-fill that constant as suggested_value, so existing
        # entries carry it without the user ever having chosen it.
        _url_override = str(options.get(OPT_SERVER_URL) or "").rstrip("/")
        self._loopback_verify_ssl: bool | None = None
        if _url_override and _url_override != DEFAULT_LOOPBACK_URL:
            self._server_url: str = _url_override
        else:
            self._server_url, self._loopback_verify_ssl = derive_loopback_url(hass)
        self._llm_api_enabled: bool = bool(
            options.get(OPT_ENABLE_LLM_API, DEFAULT_ENABLE_LLM_API)
        )
        self._secret_path: str = str(entry.data.get(DATA_SECRET_PATH, ""))
        self._config_dir: str = hass.config.path(SERVER_CONFIG_SUBDIR)
        # Worker-thread state. ``_loop`` and ``_stop_event`` are created in the
        # thread, so a stop can come before they exist; ``_stop_requested`` is
        # replaced by each async_start before Thread.start() and covers that gap
        # (#2801). _serve checks the worker's copy again before the listener,
        # where the queued stop_event.set may not have run yet.
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._stop_requested = threading.Event()
        self._thread_exc: BaseException | None = None
        # Startup phase marker (plain attribute writes: init markers from the
        # main thread, _note_startup_phase transitions from the worker). Read
        # by the readiness poll for progress detection and error messages.
        self._startup_phase: str = "not started"

    @property
    def port(self) -> int:
        """TCP port the server listens on."""
        return self._port

    @property
    def is_running(self) -> bool:
        """Return True while the worker thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    # -- lifecycle ---------------------------------------------------------

    async def async_start(self) -> None:
        """Load the bundled server, resolve the token, and start the worker.

        Raises :class:`EmbeddedServerError` on any failure. The caller is
        responsible for surfacing a repair issue — a failed start must never take
        the rest of Home Assistant down with it.
        """
        if not self._secret_path:
            raise EmbeddedServerError(
                "Server secret path missing from the config entry; "
                "reload the integration to regenerate it."
            )
        try:
            home_assistant_version = Version(HA_VERSION)
        except InvalidVersion as err:
            raise EmbeddedServerError(
                f"The in-process server could not determine whether Home "
                f"Assistant {HA_VERSION} satisfies its minimum requirement of "
                f"{MIN_EMBEDDED_HOME_ASSISTANT_VERSION}. Install a standard Home "
                "Assistant release before reloading this integration.",
                kind="start",
            ) from err
        if home_assistant_version < Version(MIN_EMBEDDED_HOME_ASSISTANT_VERSION):
            raise EmbeddedServerError(
                f"The in-process server requires Home Assistant "
                f"{MIN_EMBEDDED_HOME_ASSISTANT_VERSION} or newer; this instance "
                f"is running {HA_VERSION}. Update Home Assistant before "
                "reloading this integration.",
                kind="start",
            )

        access_token = await self.async_access_token()
        await self._hass.async_add_executor_job(self.prepare_config_dir)
        try:
            await self._hass.async_add_executor_job(prepare_server)
            await self._hass.async_add_executor_job(verify_private_modules)
            await self._hass.async_add_executor_job(load_runtime_config)
        except NativeCacheBusy as err:
            raise EmbeddedServerError(str(err), kind="start") from err
        except LoadedVersionMismatch as err:
            raise EmbeddedServerError(str(err), kind="restart") from err
        except BundleStorageError as err:
            raise EmbeddedServerError(str(err), kind="storage") from err
        except (ImportError, OSError, ValueError) as err:
            raise EmbeddedServerError(str(err), kind="package") from err

        await self.async_check_dependency_conflicts()
        self._thread_exc = None
        self._uv_server: Any = None
        self._startup_phase = "waiting for the worker thread"
        self._stop_requested = threading.Event()
        self._thread = threading.Thread(
            target=self._thread_main,
            args=(access_token,),
            name="ha-mcp-server",
            daemon=True,
        )
        self._thread.start()
        await self._async_wait_until_ready()

    async def async_stop(self) -> None:
        """Signal the worker thread to shut down and join it (bounded).

        Never blocks Home Assistant shutdown indefinitely: if the thread does not
        exit within the timeout it is logged and left to die with the process.
        Does NOT release credentials — that is reserved for
        :meth:`async_revoke_credentials` (entry removal) so a reload keeps
        working.
        """
        thread = self._thread
        if thread is None:
            return

        # Before reading the event: a worker that publishes it after this read
        # sees the request and stops itself.
        self._stop_requested.set()
        loop = self._loop
        stop_event = self._stop_event
        if loop is not None and stop_event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop_event.set)
            except RuntimeError:
                # The worker's loop closed between the is_closed() check and
                # this call (thread already exiting) - join below handles it.
                pass

        await self._hass.async_add_executor_job(thread.join, _STOP_JOIN_TIMEOUT_SECONDS)
        if thread.is_alive():
            _LOGGER.warning(
                "HA-MCP in-process server thread did not stop within %.0fs; "
                "leaving it to terminate with the process.",
                _STOP_JOIN_TIMEOUT_SECONDS,
            )
        self._thread = None
        self._loop = None
        self._stop_event = None
        self._thread_exc = None

    async def async_revoke_credentials(self) -> None:
        """Release the server's credential when the config entry is removed.

        The entry is already out of the registry, so its data is left as is.
        """
        await async_release_credentials(self._hass, self._entry.data)

    # -- server token ------------------------------------------------------

    async def async_access_token(self) -> str:
        """Return the access token the server runs with (#2427).

        Raises ``EmbeddedServerError(kind="token")`` when there is no usable
        credential; nothing is created to replace it.
        """
        try:
            return await async_server_access_token(self._hass, self._entry)
        except CredentialNeeded as err:
            raise EmbeddedServerError(err.reason, kind="token") from err

    def prepare_config_dir(self) -> None:
        """Create the server's persistent data directory (blocking)."""
        os.makedirs(self._config_dir, exist_ok=True)

    async def async_check_dependency_conflicts(self) -> None:
        """Refuse startup when the effective dependency tree violates a requirement."""
        try:
            await self._hass.async_add_executor_job(self._check_dependency_conflicts)
        except CoreAliasProbeError as err:
            raise EmbeddedServerError(str(err), kind="start") from err
        except PackageNotFoundError as err:
            raise EmbeddedServerError(str(err), kind="package") from err
        except ImportError as err:
            raise EmbeddedServerError(
                describe_dependency_failure(err, [], []), kind="dependency"
            ) from err

    def _check_dependency_conflicts(self) -> None:
        """Raise the repair matching the source of the unsatisfied dependencies.

        Blocking (metadata + manifest reads): call from an executor job or the
        worker thread, never from the event loop.
        """
        loaded_errors: dict[str, ImportError] = {}

        def verify_loaded(dist: Distribution) -> None:
            try:
                verify_shared_distribution(dist)
            except ImportError as err:
                # A stale import does not invalidate on-disk requirement or pin evidence.
                loaded_errors[str(err)] = err

        violations = audit_dependency_graph(
            private_distribution("ha-mcp").metadata["Name"],
            private_path=list(_bundled.__path__),
            verify_loaded=verify_loaded,
        )
        if violations or loaded_errors:
            shared = [violation for violation in violations if not violation.bundled]
            errors = tuple(loaded_errors.values())
            detail = describe_dependency_failure(
                None,
                violations,
                self._pinning_integrations(shared),
                loaded_errors=errors,
            )
            if restart_resolves_conflict(violations, errors):
                raise EmbeddedServerError(detail, kind="restart")
            raise EmbeddedServerError(
                detail,
                kind="dependency" if len(shared) == len(violations) else "package",
            )

    def _pinning_integrations(
        self, violations: list[DependencyViolation]
    ) -> list[PinningIntegration]:
        """Find the custom integrations forcing each violation (blocking).

        The manifest scan matches by package name; the
        :func:`requirement_forces_conflict` filter then drops integrations
        whose requirement is compatible with what the violated specifier
        needs — naming those would send the user to uninstall an innocent
        integration. This component's own domain is excluded outright: its
        packages are private, so it never pins a shared one.
        """
        pinners: list[PinningIntegration] = []
        by_package: dict[str, list[DependencyViolation]] = {}
        for violation in violations:
            by_package.setdefault(violation.package, []).append(violation)
        for package, package_violations in by_package.items():
            pinners.extend(
                pinner
                for pinner in find_pinning_integrations(
                    self._hass_config_dir, package, exclude_domains=(DOMAIN,)
                )
                if any(
                    requirement_forces_conflict(pinner.requirement, violation)
                    for violation in package_violations
                )
            )
        return pinners

    # -- worker thread -----------------------------------------------------

    def _register_embedded_connection(self, access_token: str) -> None:
        """Hand the loopback URL, admin token and config dir over in memory."""
        kwargs: dict[str, Any] = {
            "config_dir": self._hass_config_dir,
            "llm_api_enabled": self._llm_api_enabled,
        }
        if self._loopback_verify_ssl is not None:
            kwargs["verify_ssl"] = self._loopback_verify_ssl
        from custom_components.ha_mcp_tools._bundled.ha_mcp.config import (
            set_embedded_connection,
        )

        set_embedded_connection(self._server_url, access_token, **kwargs)

    def _note_startup_phase(self, phase: str) -> None:
        """Publish the worker's startup phase (a plain attribute write).

        Read by the readiness poll: a phase advance counts as progress, and the
        failure message names the phase the worker was last seen in.
        """
        self._startup_phase = phase
        _LOGGER.debug("HA-MCP in-process server startup: %s", phase)

    def _thread_main(self, access_token: str) -> None:
        """Thread entry point: stage non-secret env, then run the server.

        Only the non-secret ``HA_MCP_CONFIG_DIR`` / ``HA_MCP_EMBEDDED`` variables
        are staged here (both read lazily throughout ha_mcp), and they MUST be set
        before the first ``ha_mcp`` import so data-dir resolution and embedded-mode
        detection see them. The loopback URL and the admin token are handed to
        ha_mcp in memory inside :meth:`_serve` — never via ``os.environ``.
        """
        # Captured once, so a later start's fresh flag never reaches this worker.
        stop_requested = self._stop_requested
        os.environ["HA_MCP_CONFIG_DIR"] = self._config_dir
        os.environ["HA_MCP_EMBEDDED"] = "1"

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        # Created here and handed to _serve as a LOCAL; publishing to self
        # is one-way, for async_stop's signaling only — see async_stop's
        # zombie-thread comment for why the worker must never re-read it.
        stop_event = asyncio.Event()
        self._loop = loop
        self._stop_event = stop_event
        # After publishing: a stop that found no event above set the flag first.
        if stop_requested.is_set():
            stop_event.set()
        try:
            loop.run_until_complete(
                self._serve(access_token, stop_event, stop_requested)
            )
        except SystemExit as err:
            # uvicorn signals a startup failure (e.g. the port is already in
            # use) with SystemExit(STARTUP_FAILURE), which ``except Exception``
            # misses — live issue #1904 saw the real bind error surface only
            # in HA's generic task-exception log while the component reported
            # a bare readiness timeout. Unwrap the original error so the
            # repair issue names the actual cause; a bare SystemExit (no
            # chained exception) is reported by repr so an empty/zero exit
            # code still reads as what it is. The phase names where in
            # _serve the exit happened instead of hardcoding a bind failure.
            cause = err.__context__ or err.__cause__
            detail = str(cause) if cause is not None else repr(err)
            self._thread_exc = EmbeddedServerError(
                f"the server exited during startup ({self._startup_phase}): {detail}"
            )
            _LOGGER.error(
                "HA-MCP in-process server exited during startup (%s): %s",
                self._startup_phase,
                detail,
            )
        except Exception as err:
            _LOGGER.exception("HA-MCP in-process server thread crashed")
            cause = root_import_failure(err)
            if not isinstance(cause, ImportError):
                self._thread_exc = err
            elif (cause.name or _bundled.__name__).startswith(_bundled.__name__):
                self._thread_exc = EmbeddedServerError(str(cause), kind="package")
            else:  # a package Home Assistant supplies, not one of ours
                self._thread_exc = EmbeddedServerError(
                    describe_dependency_failure(cause, [], []), kind="dependency"
                )
        finally:
            teardown_worker_loop(loop)

    async def _serve(
        self,
        access_token: str,
        stop_event: asyncio.Event,
        stop_requested: threading.Event,
    ) -> None:
        """Build the ha-mcp server and run it until a stop is signaled.

        Mirrors the CLI HTTP runner in ``ha_mcp.__main__`` without importing it
        (that module runs process-global side effects — truststore SSL patching,
        signal handlers, ``asyncio.run`` — that must never happen in-process).
        """
        # Hand ha-mcp the loopback URL + the administrator's token in memory, before
        # the server (and its settings singleton) is built. Keeping the token out
        # of os.environ is the whole point of the in-process channel.
        self._note_startup_phase("importing the server package")
        _hamcp_config = server_module("config")

        # Drop any settings singleton cached by a PREVIOUS start in this same
        # Python process: an entry reload must re-read the override files
        # (feature flags, advanced settings) exactly like an add-on restart
        # does.
        _hamcp_config.reset_global_settings()

        self._register_embedded_connection(access_token)

        # Imported here, in the worker thread, after the connection is registered.
        from custom_components.ha_mcp_tools._bundled.ha_mcp.server import (
            HomeAssistantSmartMCPServer,
        )

        self._note_startup_phase("building the server")
        settings = _hamcp_config.get_global_settings()
        level = settings.log_level if "log_level" in settings.model_fields_set else None
        with embedded_sdk_log_level(level):
            server = HomeAssistantSmartMCPServer()
            try:
                await self._serve_http(
                    server, _hamcp_config, stop_event, stop_requested
                )
            finally:
                await shutdown_server_resources_bounded(server)

    async def _serve_http(
        self,
        server: Any,
        server_config: ModuleType,
        stop_event: asyncio.Event,
        stop_requested: threading.Event,
    ) -> None:
        """Verify the constructed server and run its HTTP listener."""
        from custom_components.ha_mcp_tools._bundled.ha_mcp.settings_ui import (
            register_settings_routes,
        )

        verify_private_modules()

        # Startup observability (no secrets): confirm the in-memory connection
        # channel actually reached the settings singleton — a sentinel here means
        # the server cannot talk to HA core and every tool call will fail.
        OAUTH_MODE_TOKEN = server_config.OAUTH_MODE_TOKEN
        OAUTH_MODE_URL = server_config.OAUTH_MODE_URL
        get_global_settings = server_config.get_global_settings

        resolved = get_global_settings()
        _LOGGER.info(
            "Embedded connection resolved: url=%s, token=%s (requested url=%s)",
            resolved.homeassistant_url,
            "set"
            if resolved.homeassistant_token not in ("", OAUTH_MODE_TOKEN)
            else "SENTINEL-MISSING",
            self._server_url,
        )
        if resolved.homeassistant_url in (
            "",
            OAUTH_MODE_URL,
        ) or resolved.homeassistant_token in ("", OAUTH_MODE_TOKEN):
            # Refuse to serve: a sentinel connection means every tool call
            # would fail while the bring-up still looked successful (webhook
            # registered, connect-URL notification shown). Raising propagates
            # via _thread_exc -> the readiness probe -> a repair issue, which
            # is the honest outcome (live-found signal-swallow). URL and
            # token are checked SYMMETRICALLY - today they can only fail
            # jointly, but the guard must catch a future regression in
            # either half of the in-memory channel.
            raise EmbeddedServerError(
                "The in-process settings channel did not apply - the server "
                "has no Home Assistant connection (sentinel URL or token). "
                "Refusing to start."
            )

        # Parity with the CLI HTTP runner: serve the web settings UI under the
        # same secret path as the MCP endpoint.
        self._note_startup_phase("registering web routes")
        register_settings_routes(server.mcp, server, secret_path=self._secret_path)

        # Parity with the CLI HTTP runner: answer a browser GET on the MCP path
        # with the friendly landing page (405 + setup guidance) instead of a
        # bare "Method Not Allowed" — both on the direct URL and through the
        # ingress webhook.
        server_module("browser_landing").register_browser_landing(
            server.mcp, self._secret_path
        )

        # Parity with the CLI HTTP runner: demote the MCP SDK/fastmcp log
        # noise (routine stateless teardown, benign tool-validation
        # tracebacks, disconnect-caused "session crashed" tracebacks) that
        # every other HTTP launcher already filters.
        _install_log_filters()

        # Own the uvicorn server instead of calling mcp.run_async(): cancelling
        # run_async's task does NOT release the listening socket in-process
        # (live-found: the next bring-up failed with EADDRINUSE and uvicorn's
        # lifespan generator raised "athrow(): asynchronous generator is
        # already running"). The CLI never sees this because its process exits.
        # This mirrors fastmcp 3.4.2's run_http_async internals (http_app +
        # uvicorn.Config defaults + _lifespan_manager), pinned by ha-mcp.
        uvicorn = bundled_module("uvicorn")

        default_host_origin_guard_off()
        listener = DirectListener(self._bind_host, self._port)

        app, proxy_headers = listener.wrap(
            server.mcp.http_app(path=self._secret_path, stateless_http=True)
        )
        config = uvicorn.Config(
            app,
            host=self._bind_host,
            proxy_headers=proxy_headers,
            port=self._port,
            timeout_graceful_shutdown=2,
            lifespan="on",
            # HTTP-ONLY listener, so no WebSocket protocol is loaded. uvicorn
            # resolves its ``ws`` class EAGERLY in Config.load(), and
            # "websockets-sansio" imports the SHARED websockets package — the
            # unowned, tearable copy ha-mcp vendors its own to stay clear of
            # (#2135/#2146); a torn shared install crashed this server at
            # startup. "none" imports nothing; the MCP app serves Streamable
            # HTTP only. Pinned by tests/src/unit/ci/test_vendored_websockets.py.
            ws="none",
            # Don't reconfigure HA's root logger; access lines carry the secret path.
            log_config=None,
            access_log=False,
            timeout_keep_alive=SERVER_KEEPALIVE_SECONDS,
        )
        uv_server = self._uv_server = uvicorn.Server(config)

        self._note_startup_phase("starting the HTTP listener")
        try:
            async with server.mcp._lifespan_manager():
                # A stop that came during the cold import, the server build or
                # the lifespan entry may not have set stop_event yet: async_stop
                # queues that set with call_soon_threadsafe and sets
                # stop_requested first. Without this check a stopped worker
                # would still bind the port.
                if stop_requested.is_set():
                    _LOGGER.debug(
                        "HA-MCP in-process server stopped before its HTTP "
                        "listener started"
                    )
                    return
                try:
                    serve_kwargs = listener.bind()
                except OSError as err:
                    # Report a busy port as uvicorn does for its own bind.
                    raise SystemExit(3) from err
                stop_task = asyncio.create_task(stop_event.wait())
                serve_task = asyncio.create_task(uv_server.serve(**serve_kwargs))
                done, _pending = await asyncio.wait(
                    {serve_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if stop_task in done:
                    # Graceful shutdown through uvicorn's own path: waits out
                    # in-flight requests (2s cap), runs lifespan shutdown, and
                    # deterministically releases the socket for the next
                    # bring-up.
                    uv_server.should_exit = True
                    await serve_task
                else:
                    stop_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await stop_task
                    # Surface a server that exited on its own (bind failure,
                    # etc.).
                    serve_task.result()
        finally:
            listener.close()

    def _progress_signature(self) -> tuple[int, str]:
        """Snapshot the observable startup progress of the worker thread.

        ``len(sys.modules)`` moves continuously while the worker grinds
        through a cold import (the single longest startup step — minutes on
        slow hardware, issue #1904), and the published phase moves between
        steps. Any change in the pair counts as progress. The module count is
        PROCESS-wide — an approximation: nothing finer-grained is observable
        from outside a thread stuck inside one ``import`` statement, and any
        other HA thread importing concurrently also refreshes the stall
        budget. Erring toward patience is the point; the absolute cap bounds
        the wait regardless.
        """
        return (len(sys.modules), self._startup_phase)

    async def _async_wait_until_ready(self) -> None:
        """Poll a loopback TCP connect until the server accepts, or fail.

        Patience is progress-based: the wait only gives up when there is no
        observable progress for ``READY_STALL_TIMEOUT_SECONDS`` (or the
        absolute ``READY_TOTAL_CAP_SECONDS`` ceiling is hit). A slow cold
        import keeps the wait alive; a wedged worker is caught by the stall
        budget on a quiet instance, by the cap at the latest (the progress
        signal is process-wide). On failure stops the thread and raises
        :class:`EmbeddedServerError` so the caller leaves the webhook
        unregistered and files a repair issue.
        """
        start = self._hass.loop.time()
        last_progress = start
        last_signature = self._progress_signature()
        probe = LoopbackProbe(self._port)
        while True:
            if self._thread_exc is not None:
                raise _worker_startup_failure(self._thread_exc)
            if self._thread is not None and not self._thread.is_alive():
                raise EmbeddedServerError(
                    "HA-MCP in-process server thread exited during startup."
                )
            if await self._async_server_ready(probe):
                _LOGGER.info(
                    "HA-MCP in-process server is listening on %s:%d",
                    self._bind_host,
                    self._port,
                )
                return
            now = self._hass.loop.time()
            signature = self._progress_signature()
            if signature != last_signature:
                last_signature = signature
                last_progress = now
            if now - start >= READY_TOTAL_CAP_SECONDS:
                failure = (
                    f"HA-MCP in-process server did not become reachable on "
                    f"port {self._port} within {READY_TOTAL_CAP_SECONDS:.0f}s "
                    f"(last startup phase: {self._startup_phase})."
                )
                break
            if now - last_progress >= READY_STALL_TIMEOUT_SECONDS:
                failure = (
                    f"HA-MCP in-process server did not become reachable on "
                    f"port {self._port}: no startup progress observed for "
                    f"{READY_STALL_TIMEOUT_SECONDS:.0f}s (last phase: "
                    f"{self._startup_phase}; {now - start:.0f}s since start)."
                )
                break
            await asyncio.sleep(READY_POLL_INTERVAL_SECONDS)

        # Gave up — tear the thread down so we never leave a half-started
        # server behind an unregistered webhook.
        await self.async_stop()
        raise EmbeddedServerError(failure)

    async def _async_server_ready(self, probe: LoopbackProbe) -> bool:
        """Return True once this worker's uvicorn answers ``probe``."""
        if not (self._uv_server and self._uv_server.started):
            return False
        answered = await probe.async_answered(self._hass)
        if probe.failure is not None:
            await self.async_stop()
            raise EmbeddedServerError(probe.failure, kind="restart")
        return answered
