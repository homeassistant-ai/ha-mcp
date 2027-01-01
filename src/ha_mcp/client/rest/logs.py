"""The logbook, and the Core, app and system-service logs."""

import asyncio
import json
import logging
import os
from typing import Any

import httpx

from ..._version import get_supervisor_base_url, is_running_in_addon
from ..error_log_journald import (
    JournaldPage,
    container_page,
    first_cursor,
    journald_page,
)
from ..exceptions import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)
from ..models import ErrorLogPage
from ..supervisor_client import make_supervisor_httpx_client
from .transport import RestTransport

logger = logging.getLogger(__name__)


# Smallest log window this client requests. Supervisor's Range syntax addresses
# a newest-anchored window by its first entry, so a one-entry one is
# inexpressible (``entries=:0:1`` reads from the OLDEST entry instead);
# Supervisor coerces its own ``?lines=1`` to 2 (supervisor/api/host.py) and this
# client mirrors that on every route, so all install types serve the same slice.
# Shared with the tool layer, which sizes its fetch window against it.
MIN_LOG_WINDOW_LINES = 2


class LogsMixin(RestTransport):
    """Log reads on each install type's route."""

    async def get_logbook(
        self,
        entity_id: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        context_id: str | None = None,
    ) -> list[dict[str, Any]] | None:
        """
        Get logbook entries.

        Args:
            entity_id: Optional entity ID to filter
            start_time: Optional start time (ISO format) - used as URL path component
            end_time: Optional end time (ISO format) - used as query parameter
            context_id: Optional context ID filter - used as query parameter

        Returns:
            Logbook entries, or None when the reply was not a row list.
        """
        logger.debug(
            f"Fetching logbook entries for entity: {entity_id}, start: {start_time}, end: {end_time}, context: {context_id}"
        )

        # Build endpoint - start_time goes in URL path if provided
        if start_time:
            endpoint = f"/logbook/{start_time}"
        else:
            endpoint = "/logbook"

        # Build query parameters
        params = {}
        if entity_id:
            params["entity"] = entity_id
        if end_time:
            params["end_time"] = end_time
        if context_id:
            params["context_id"] = context_id

        result = await self._request("GET", endpoint, params=params)
        if isinstance(result, list):
            return result
        return None

    async def _supervisor_core_logs(self, range_header: str) -> JournaldPage:
        """Fetch one journald window straight from Supervisor, with its cursor."""
        response = await self._supervisor_logs_response(
            "core",
            headers={"Accept": "text/plain", "Range": range_header},
            params={"no_colors": "true"},
        )
        return JournaldPage(response.text, first_cursor(response))

    async def _proxied_core_logs(self, range_header: str) -> JournaldPage:
        """The same window through HA Core's hassio proxy."""
        response = await self._raw_request(
            "GET",
            "/hassio/core/logs",
            headers={"Accept": "text/plain", "Range": range_header},
            params={"no_colors": "true"},
        )
        return JournaldPage(response.text, first_cursor(response))

    async def get_error_log(self, lines: int, offset: int | str = 0) -> ErrorLogPage:
        """Get a bounded window of the Home Assistant error log.

        ``lines`` is the number of log lines to fetch and ``offset`` how many
        newer lines to skip, counted back from the most recent one; both are
        floored/served at ``MIN_LOG_WINDOW_LINES``. Returns the window text and
        whether older history remains behind it. The window is mandatory: the
        unconditional 20,000-line fetch this replaces made Supervisor assemble
        a journald slice for 15+ minutes on real hardware (#2279).

        The whole body runs under one ``asyncio.timeout(self.timeout)``. That
        is the only bound that holds here: ``httpx.Timeout`` applies per I/O
        operation, so a server trickling bytes while it assembles the body
        resets the read timeout indefinitely and no per-attempt timeout ever
        fires — the mechanism behind #2279's hang. The deadline covers the
        install-class probe, the log fetch and the ``has_more`` probe together.

        Three-way branch depending on how this client reaches HA:

        - **Addon context** (``is_running_in_addon()`` True — i.e.
          ``SUPERVISOR_TOKEN`` is set, meaning this process is the
          ha-mcp add-on container talking to the Supervisor sibling):
          go direct to Supervisor REST at
          ``http://supervisor/core/logs``.
        - **External client → HAOS/Supervised** (``is_running_in_addon()``
          False AND ``hassio`` is listed in HA's loaded components): use
          the HA Core hassio proxy at ``/api/hassio/core/logs`` with the
          user LLA. ``/api/error_log`` is unregistered by design on
          Supervised installs — HA Core's ``bootstrap.py:646-671`` sets
          ``err_log_path = None`` when ``SUPERVISOR`` is in the env, so
          ``hass.data[DATA_LOGGING]`` is never populated and the
          ``APIErrorLog`` view (``api/__init__.py:89-90``) never registers.
          The hassio proxy reaches the same underlying log stream.
        - **External client → Container/pip HA** (neither of the above):
          the whole-file ``/api/error_log``.

        The two Supervisor-backed branches express the window as a journald
        ``Range`` header, either anchored on the newest entry (integer
        ``offset``) or on an opaque cursor token from an earlier page; see
        :mod:`ha_mcp.client.error_log_journald`. Working from Supervisor's
        ``X-First-Cursor`` keeps a page stable while Home Assistant logs more
        lines between two calls. ``/api/error_log`` is a whole-file plain-text
        endpoint with no window support, so the container branch reads the file
        and applies the same window client-side, where paging is exact and
        integer offsets stay the contract.

        The middle branch was discovered by the HAOS E2E tier (#1326): the
        test harness runs ha-mcp externally against a booted HAOS, hits
        the unregistered endpoint, and the old binary branch surfaced as
        a confusing 404. Verified end-to-end with the user's real HAOS
        and against HA Core source.

        Raises:
            HomeAssistantAuthError: 401, or empty ``SUPERVISOR_TOKEN`` on
                the addon branch.
            HomeAssistantAPIError: 403 (role too low — addon needs
                ``hassio_role: manager``), 404, other non-2xx.
            HomeAssistantConnectionError: Network, timeout, or transport
                error.
        """
        window = max(lines, MIN_LOG_WINDOW_LINES)
        try:
            async with asyncio.timeout(self.timeout):
                if is_running_in_addon():
                    logger.debug(
                        "Fetching error log via Supervisor direct (core service)"
                    )
                    return await journald_page(
                        window, offset, self._supervisor_core_logs
                    )

                if await self._is_supervised_install():
                    logger.debug(
                        "Fetching error log via HA Core /hassio/core/logs proxy "
                        "(supervised)"
                    )
                    return await journald_page(window, offset, self._proxied_core_logs)

                if isinstance(offset, str):
                    raise HomeAssistantAPIError(
                        "A cursor token cannot be continued without the HA-MCP "
                        "component on this install; start a new read without the token"
                    )
                response = await self._raw_request(
                    "GET", "/error_log", headers={"Accept": "text/plain"}
                )
                return container_page(response.text, window, offset)
        except TimeoutError as e:
            raise HomeAssistantConnectionError(
                f"Timeout fetching the error log after {self.timeout}s: "
                f"{str(e) or type(e).__name__}"
            ) from e

    async def _is_supervised_install(self) -> bool:
        """Detect whether the target HA is a Supervised / HAOS install.

        Asks Core for its config once per client instance and returns
        ``"hassio" in components``, which does not change while Core runs, so
        either answer is kept.

        Without an answer it returns False and asks again on the next call. A
        rejected token raises instead: going on as "not supervised" would read
        ``/api/error_log``, which Core does not register under ``SUPERVISOR``,
        and turn the auth failure into a 404.
        """
        if self._supervised_detected is not None:
            return self._supervised_detected
        try:
            config = await self.get_config()
        except (HomeAssistantConnectionError, HomeAssistantCommandError) as exc:
            if isinstance(exc.__cause__, HomeAssistantAuthError):
                raise exc.__cause__ from exc
            logger.warning(
                "Supervised-install probe failed (fail-open to non-supervised): %r",
                exc,
            )
            return False
        components = config.get("components", []) if isinstance(config, dict) else []
        is_supervised = isinstance(components, list) and "hassio" in components
        self._supervised_detected = is_supervised
        return is_supervised

    async def get_addon_logs(self, slug: str, lines: int | None = None) -> str:
        """Fetch an add-on's container logs.

        Branch on ``is_running_in_addon()``, which requires a truthy
        ``SUPERVISOR_TOKEN`` and excludes ``HA_MCP_EMBEDDED``: inside the app
        (add-on) container goes directly to the Supervisor
        REST API at ``http://supervisor/addons/{slug}/logs`` (over the app's
        socket when it has one). The HA Core proxy at
        ``/api/hassio/addons/{slug}/logs`` rejects an app's request for this path
        on current HA Core releases (see #1116) — the direct path bypasses
        HA Core entirely and is the documented Supervisor contract.

        On non-addon installs (Docker, pip pointing at a normal
        HA URL), falls back to the HA Core proxy path. That path requires an
        admin LLA but works fine when not invoked from the add-on container.

        ``lines`` sets the journald window Supervisor serves via its
        ``?lines=`` query param (supervisor/api/host.py). Without it,
        Supervisor returns only its default window (``DEFAULT_LINES = 100``
        in supervisor/api/const.py) — which silently capped every larger
        caller-side limit before this param existed. Both branches carry
        it: the direct endpoint parses the query natively, and HA Core's
        hassio proxy forwards ``request.query`` upstream
        (homeassistant/components/hassio/http.py).

        Both branches return ``text/plain`` log content.

        Raises:
            HomeAssistantAuthError: 401 response, or ``SUPERVISOR_TOKEN`` empty
                at call time on the addon branch.
            HomeAssistantAPIError: 403 (unrecognized token, missing
                ``hassio_api``, or insufficient ``hassio_role``), 404
                (unknown slug), or other non-2xx. The
                ``status_code`` attribute lets callers map to specific
                suggestions.
            HomeAssistantConnectionError: Network, timeout, or transport error.
        """
        if is_running_in_addon():
            return await self._get_addon_logs_via_supervisor(slug, lines=lines)

        logger.debug(f"Fetching addon logs for slug={slug} via HA Core proxy")
        return await self._proxied_logs_get(f"addons/{slug}", lines)

    async def _proxied_logs_get(self, path: str, lines: int | None) -> str:
        """Fetch ``text/plain`` logs through HA Core's hassio proxy.

        Wrapped in an overall wall-clock deadline for the same reason as the
        error-log routes (#2279): ``httpx.Timeout`` applies per I/O operation,
        so a server trickling bytes while assembling the body resets the read
        timeout indefinitely, and the deadline is the only bound that holds.
        It caps the whole ``_raw_request`` retry envelope.
        """
        try:
            async with asyncio.timeout(self.timeout):
                response = await self._raw_request(
                    "GET",
                    f"/hassio/{path}/logs",
                    headers={"Accept": "text/plain"},
                    params={
                        "no_colors": "true",
                        **({"lines": lines} if lines is not None else {}),
                    },
                )
        except TimeoutError as e:
            raise HomeAssistantConnectionError(
                f"Timeout fetching /hassio/{path}/logs from Home Assistant "
                f"after {self.timeout}s: {str(e) or type(e).__name__}"
            ) from e
        return response.text

    @staticmethod
    def _supervisor_error_message(text_body: str, reason_phrase: str) -> str:
        """Extract a human message from a Supervisor 4xx/5xx body.

        Supervisor returns ``{"result":"error","message":"..."}`` on some paths;
        prefer that message, then fall back to the raw text, reason phrase, or a
        placeholder.
        """
        message = ""
        try:
            envelope = json.loads(text_body) if text_body else None
            if isinstance(envelope, dict):
                msg = envelope.get("message")
                if isinstance(msg, str) and msg:
                    message = msg
        except json.JSONDecodeError:
            # Body wasn't a JSON envelope; fall back to raw text below.
            pass
        if not message:
            message = text_body.strip() or reason_phrase or "<empty body>"
        return message

    async def _supervisor_logs_get(
        self,
        path: str,
        lines: int | None = None,
    ) -> str:
        """Fetch ``text/plain`` logs from a Supervisor REST endpoint.

        ``path`` is everything between ``http://supervisor/`` and ``/logs``:

        - ``"addons/<slug>"`` for app (add-on) container logs
        - ``"<service>"`` (where service ∈ {supervisor, host, core, dns, audio,
          multicast}) for system-service logs

        ``lines`` maps to the endpoint's ``?lines=`` journald-window query
        param; omitted → Supervisor's 100-line default window.

        Bypasses ``HomeAssistantClient.httpx_client`` because that client targets
        Home Assistant Core through ``http://supervisor/core/api``, while logs
        belong to Supervisor at ``http://supervisor``. The request goes over
        the app's Supervisor socket when Supervisor gave it one, otherwise over
        plain HTTP on the internal ``hassio`` docker network — see
        SECURITY.md § "Local network is the trusted zone". Over TCP both
        clients use the same ``SUPERVISOR_TOKEN``; the Core proxy requires
        ``homeassistant_api``, while
        system-service and arbitrary app-log paths require ``hassio_api`` and
        ``hassio_role: manager``. The recognized-app-token exception is
        ``/addons/self/logs``.

        Raises:
            HomeAssistantAuthError: ``SUPERVISOR_TOKEN`` absent at call time,
                or 401 from Supervisor.
            HomeAssistantAPIError: 403 (unrecognized token, missing
                ``hassio_api``, or insufficient role), 404, other 4xx/5xx.
                Parses Supervisor's ``{"result":"error","message":"..."}``
                JSON envelope before
                falling back to text body / reason phrase / placeholder.
            HomeAssistantConnectionError: Timeout or transport error, with
                distinct messages so callers can tell them apart.
        """
        headers = {"Accept": "text/plain"}
        # Presence-triggered flag: journald output carries ANSI escapes otherwise.
        params: dict[str, Any] = {"no_colors": "true"}
        if lines is not None:
            params["lines"] = lines
        logger.debug(
            "Fetching %s/%s/logs via Supervisor direct (lines=%s)",
            get_supervisor_base_url(),
            path,
            lines,
        )
        response = await self._supervisor_logs_response(path, headers, params)
        return response.text

    async def _supervisor_logs_response(
        self,
        path: str,
        headers: dict[str, str],
        params: dict[str, Any],
        selection: str = "",
    ) -> httpx.Response:
        """Send one Supervisor ``/logs<selection>`` request and map its failures.

        Split from ``_supervisor_logs_get`` so the error-log route can read
        Supervisor's ``X-First-Cursor`` while plain-text callers keep the body.
        """
        token = os.environ.get("SUPERVISOR_TOKEN", "")
        if not token:
            # The is_running_in_addon() gate already keys off SUPERVISOR_TOKEN
            # being truthy, so a direct caller landing here without one is a
            # detection/config mismatch — fail-fast with a distinct message
            # so operators don't read it as "token rejected".
            raise HomeAssistantAuthError(
                f"Supervisor token absent at call time for /{path}/logs "
                "(addon-mode gate fired but SUPERVISOR_TOKEN env var not set)"
            )
        relative_path = f"/{path}/logs{selection}"

        try:
            async with asyncio.timeout(self.timeout):
                async with make_supervisor_httpx_client(
                    timeout=httpx.Timeout(self.timeout),
                    verify=self.verify_ssl,
                ) as client:
                    response = await client.get(
                        relative_path,
                        headers=headers,
                        params=params,
                    )
        except (TimeoutError, httpx.TimeoutException) as e:
            raise HomeAssistantConnectionError(
                f"Timeout fetching /{path}/logs from Supervisor after "
                f"{self.timeout}s: {str(e) or type(e).__name__}"
            ) from e
        except httpx.HTTPError as e:
            raise HomeAssistantConnectionError(
                f"Transport error fetching /{path}/logs from Supervisor: {e}"
            ) from e

        if response.status_code == 401:
            raise HomeAssistantAuthError(f"Invalid Supervisor token for /{path}/logs")
        if response.status_code == 403:
            # Supervisor uses 403 for an unrecognized app token, missing
            # hassio_api permission, or a hassio_role that cannot access this
            # endpoint. The default-to-manager role bump fixed #1116, but it is
            # not the only possible cause.
            logger.warning(
                "Supervisor returned 403 for /%s/logs — check token, hassio_api, "
                "and hassio_role (need 'manager')",
                path,
            )
            raise HomeAssistantAPIError(
                f"Supervisor forbids /{path}/logs (403) — token may be unrecognized, "
                "app may lack hassio_api, or hassio_role may not allow this endpoint "
                "(manager required)",
                status_code=403,
                response_data={"path": path},
            )
        if response.status_code >= 400:
            text_body = response.text
            message = self._supervisor_error_message(text_body, response.reason_phrase)
            logger.warning(
                "Supervisor returned %s for /%s/logs: %s",
                response.status_code,
                path,
                message,
            )
            raise HomeAssistantAPIError(
                f"API error: {response.status_code} - {message}",
                status_code=response.status_code,
                response_data={"message": text_body, "path": path},
            )
        return response

    async def _get_addon_logs_via_supervisor(
        self, slug: str, lines: int | None = None
    ) -> str:
        """Fetch app (add-on) container logs directly from Supervisor REST.

        Distinct from ``bug_report_sources._fetch_addon_logs``: that auxiliary
        helper uses the app self-service path ``/addons/self/logs`` and may skip
        failures. This helper takes arbitrary slugs and surfaces failures because
        callers (``ha_get_logs(source="supervisor", slug=...)``) need them.
        Arbitrary app-log slugs require a recognized app token with ``hassio_api``
        and ``hassio_role: manager``; ``/addons/self/logs`` bypasses the role and
        API-permission checks but still requires a recognized app token.

        Delegates to ``_supervisor_logs_get`` so error handling stays in
        lockstep with ``_get_system_service_logs``.
        """
        return await self._supervisor_logs_get(f"addons/{slug}", lines=lines)

    async def _get_system_service_logs(
        self, service: str, lines: int | None = None
    ) -> str:
        """Fetch HA system-service logs.

        ``service`` is a Supervisor-managed service, such as ``supervisor``,
        ``host`` or ``core``. This helper performs no validation: the selected
        direct-Supervisor or Core-proxy route rejects a name it does not serve.

        Branch on ``is_running_in_addon()`` — mirror of ``get_addon_logs``:
        inside the app (add-on) container goes directly to Supervisor at
        ``http://supervisor/{service}/logs``, over the app's socket when it has
        one (``hassio_api`` and ``hassio_role: manager`` required). On non-app
        installs (Docker
        without Supervisor, pip pointing at a normal HA URL),
        falls back to the HA Core proxy at ``/api/hassio/{service}/logs``.

        HA Core's hassio proxy accepts ``/cli`` and ``/observer`` too, but
        Supervisor serves no log route for either, so those always 404.
        """
        if is_running_in_addon():
            return await self._supervisor_logs_get(service, lines=lines)

        logger.debug(f"Fetching {service} logs via HA Core proxy")
        return await self._proxied_logs_get(service, lines)
