"""The HTTP and WebSocket transport every part of the client sends through."""

import asyncio
import logging
from typing import Any, Self
from urllib.parse import quote

import httpx

from ..._vendor.websockets.exceptions import WebSocketException
from ...config import get_global_settings
from ..admin_routes import is_admin_only_route
from ..exceptions import (
    HomeAssistantAdminRequiredError,
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
    HomeAssistantError,
)
from ..tls_notice import log_unverified_tls
from ..transport_errors import is_ssl_error, redirect_refusal
from ..ws_command import send_ws_command

logger = logging.getLogger(__name__)

# The names other modules import from here.
__all__ = [
    "NON_ADMIN_TOKEN_WARNING",
    "RestTransport",
    "_RETRYABLE_GATEWAY_STATUS",
]


# Transient gateway statuses from a reverse proxy / Supervisor ingress — HA Core
# restarting or briefly overloaded behind it. Retried for SAFE METHODS ONLY.
#
# None of them proves Home Assistant did not execute the request: RFC 9110 has
# 502 as "received an invalid response from an inbound server", which a proxy
# only sends after reaching it, and 504 as the upstream answering too slowly.
# #1623 extended the retry to writes on the premise that "a gateway 5xx means
# the request never reached the backend"; that premise is false, and replaying
# a write can double-apply it — fire an event twice, run a script twice, or
# turn a completed DELETE into a misleading 404 on the replay.
#
# The flake class #1623 fixed was a 502 storm failing ~190 tests at once, which
# is overwhelmingly reads; those keep the retry. A write that fails loudly is
# recoverable by the caller, which a silent double-apply is not.
_RETRYABLE_GATEWAY_STATUS = frozenset({502, 503, 504})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MAX_REQUEST_ATTEMPTS = 3

NON_ADMIN_TOKEN_WARNING = (
    "ha-mcp does not officially support non-admin Home Assistant tokens. They "
    "still work, but admin-only operations fail. Use a long-lived access token "
    "from an administrator's profile for full access."
)

_ADMIN_ONLY_401_MESSAGE = (
    "Home Assistant returned 401 for an admin-only endpoint: "
    "the token is invalid or its user is not an administrator"
)


class RestTransport:
    """Connection, admin-route guard, retries and the reads other parts share."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        timeout: int | None = None,
        verify_ssl: bool | None = None,
        is_admin: bool | None = None,
        admin_route_refused: bool = False,
    ):
        """
        Initialize Home Assistant client.

        Args:
            base_url: Home Assistant URL (defaults to config)
            token: Long-lived access token (defaults to config)
            timeout: Request timeout in seconds (defaults to config)
            verify_ssl: Whether to verify the HA server's TLS certificate
                (defaults to ``settings.verify_ssl``). Pass False to allow
                self-signed certs or hostname mismatches.
            is_admin: Whether the token's user is an administrator, when
                another client for the same token already knows.
            admin_route_refused: Whether another client for the same token
                already got a 401 on an admin-only request.
        """
        if base_url is None or token is None or verify_ssl is None:
            settings = get_global_settings()
            self.base_url = (base_url or settings.homeassistant_url).rstrip("/")
            self.token = token or settings.homeassistant_token
            self.timeout = timeout if timeout is not None else settings.timeout
            self.verify_ssl = (
                verify_ssl if verify_ssl is not None else settings.verify_ssl
            )
        else:
            self.base_url = base_url.rstrip("/")
            self.token = token
            self.timeout = timeout if timeout is not None else 30  # Default timeout
            self.verify_ssl = verify_ssl

        if not self.verify_ssl:
            log_unverified_tls(logger, "Home Assistant REST client", self.base_url)

        # Create HTTP client with authentication headers
        self.httpx_client = httpx.AsyncClient(
            base_url=f"{self.base_url}/api",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(self.timeout),
            verify=self.verify_ssl,
        )

        # Lazy-populated by ``_is_supervised_install``. ``None`` means
        # "not probed yet"; ``True`` is cached for the session lifetime
        # (HAOS-ness can't change at runtime). ``False`` is NOT cached so a
        # transient probe failure on the first call doesn't permanently
        # disable the supervised branch — subsequent calls re-probe.
        self._supervised_detected: bool | None = None

        # Whether the token's user is an admin; ``None`` until Home Assistant
        # has answered. See ``token_is_admin`` and ``guarded_request``.
        self._is_admin: bool | None = is_admin
        # Set by a 401 on an admin-only route or service call, so no further
        # admin-only request is sent over REST. See ``guarded_request``.
        self._admin_route_refused = admin_route_refused
        self._admin_route_lock = asyncio.Lock()

        logger.info(f"Initialized Home Assistant client for {self.base_url}")

    async def __aenter__(self) -> Self:
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Async context manager exit."""
        await self.close()

    async def close(self) -> None:
        """Close HTTP client."""
        await self.httpx_client.aclose()
        logger.debug("Closed Home Assistant client")

    @staticmethod
    def _error_message_from_response(
        response: httpx.Response,
    ) -> tuple[str, dict[str, Any]]:
        """Build a human message and structured error data from a 4xx/5xx body.

        Prefers the JSON ``message`` field; falls back to reason phrase or a
        placeholder when the body is empty or unparseable.
        """
        try:
            error_data = response.json()
        except Exception:  # noqa: BLE001
            error_data = {"message": response.text}

        message = error_data.get("message")
        if not message or not message.strip():
            message = response.reason_phrase or "<empty body>"
        return message, error_data

    async def _raw_request(
        self, method: str, endpoint: str, **kwargs: Any
    ) -> httpx.Response:
        """Authenticated request that returns the raw httpx.Response.

        Handles auth, HTTP 4xx/5xx, and transport errors in one place.
        Callers parse the body themselves (JSON via `_request`, text via
        `get_addon_logs`, etc.). Transient gateway errors (502/503/504) are
        retried with bounded exponential backoff for safe methods only; a write
        is never replayed.

        Raises:
            HomeAssistantAdminRequiredError: Admin-only route refused without
                being sent (see ``guarded_request``).
            HomeAssistantAuthError: 401 response.
            HomeAssistantAPIError: Non-2xx response (with status_code and
                response_data set from JSON body when possible).
            HomeAssistantConnectionError: Network, timeout, transport or redirect.
        """
        backoff = 0.5
        for attempt in range(1, _MAX_REQUEST_ATTEMPTS + 1):
            try:
                response = await self.guarded_request(method, endpoint, **kwargs)

                if response.status_code == 401:
                    raise HomeAssistantAuthError(
                        _ADMIN_ONLY_401_MESSAGE
                        if is_admin_only_route(method, endpoint)
                        else "Invalid authentication token"
                    )

                if 300 <= response.status_code < 400:
                    raise redirect_refusal(self.base_url, response)

                if response.status_code >= 400:
                    message, error_data = self._error_message_from_response(response)

                    retryable = (
                        response.status_code in _RETRYABLE_GATEWAY_STATUS
                        and method.upper() in _SAFE_METHODS
                    )
                    if retryable and attempt < _MAX_REQUEST_ATTEMPTS:
                        logger.warning(
                            f"Transient {response.status_code} from Home Assistant "
                            f"(attempt {attempt}/{_MAX_REQUEST_ATTEMPTS}), retrying "
                            f"in {backoff}s: {message}"
                        )
                        await asyncio.sleep(backoff)
                        backoff *= 2
                        continue

                    raise HomeAssistantAPIError(
                        f"API error: {response.status_code} - {message}",
                        status_code=response.status_code,
                        response_data=error_data,
                    )

                return response

            except httpx.ConnectError as e:
                if is_ssl_error(e) and self.verify_ssl:
                    raise HomeAssistantConnectionError(
                        f"TLS verification failed for {self.base_url}: {e}. "
                        "If this is a self-signed certificate or hostname "
                        "mismatch, set HA_VERIFY_SSL=false to skip verification."
                    ) from e
                raise HomeAssistantConnectionError(
                    f"Failed to connect to Home Assistant: {e}"
                ) from e
            except httpx.TimeoutException as e:
                raise HomeAssistantConnectionError(f"Request timeout: {e!r}") from e
            except httpx.HTTPError as e:
                raise HomeAssistantConnectionError(f"HTTP error: {e}") from e

        # Unreachable: the final attempt takes the non-retry branch and raises.
        raise AssertionError("_raw_request retry loop exhausted without returning")

    async def guarded_request(
        self, method: str, endpoint: str, **kwargs: Any
    ) -> httpx.Response:
        """Send a request, unless it is an admin-only route this token can't use.

        Raises ``HomeAssistantAdminRequiredError`` without sending when the
        token is known to be a non-admin's, or after an admin-only request got
        401. While Home Assistant has not answered whether the token is an
        admin's, admin-only requests go out one at a time and the first
        response settles it: a 401 stops further ones, and a 2xx proves the
        token is an admin's (a 404 or 405 can come before the admin gate).
        """
        if not is_admin_only_route(method, endpoint):
            return await self.httpx_client.request(method, endpoint, **kwargs)
        if self._is_admin is True:
            response = await self.httpx_client.request(method, endpoint, **kwargs)
            self._note_admin_route_response(response)
            return response
        async with self._admin_route_lock:
            route = f"{method.upper()} /api/{endpoint.lstrip('/')}"
            if self._admin_route_refused:
                raise HomeAssistantAdminRequiredError(
                    f"{route} not sent: an earlier admin-only request got 401 "
                    "(the token is invalid or its user is not an administrator)"
                )
            is_admin = await self.token_is_admin()
            if is_admin is False:
                raise HomeAssistantAdminRequiredError(
                    f"{route} is admin-only in Home Assistant and this token's "
                    "user is not an administrator"
                )
            response = await self.httpx_client.request(method, endpoint, **kwargs)
            if is_admin is None and 200 <= response.status_code < 300:
                self._is_admin = True
            self._note_admin_route_response(response)
            return response

    def _note_admin_route_response(self, response: httpx.Response) -> None:
        if response.status_code == 401:
            self._is_admin = None
            self._admin_route_refused = True

    @property
    def admin_route_refused(self) -> bool:
        """Whether admin-only requests are being refused for this token."""
        return self._is_admin is False or self._admin_route_refused

    @property
    def known_is_admin(self) -> bool | None:
        """The cached answer to ``token_is_admin``, without asking."""
        return self._is_admin

    async def token_is_admin(self) -> bool | None:
        """Whether this token's user is a Home Assistant administrator.

        ``None`` when Home Assistant gave no answer; only a definite answer is
        cached. The first non-admin answer logs ``NON_ADMIN_TOKEN_WARNING``.
        """
        if self._is_admin is None:
            user = await self._current_user()
            is_admin = user.get("is_admin") if user else None
            if not isinstance(is_admin, bool):
                return None
            self._is_admin = is_admin
            if not is_admin:
                logger.warning(
                    "The Home Assistant token for %s belongs to a non-admin user. %s",
                    self.base_url,
                    NON_ADMIN_TOKEN_WARNING,
                )
        return self._is_admin

    async def _current_user(self) -> dict[str, Any] | None:
        """``auth/current_user`` for this token, or ``None`` when it can't be asked.

        Asked over WebSocket because ``auth/current_user`` answers every user;
        REST has no such route, only admin-only ones whose 401 would count
        toward ``http.ban``. It uses a connection of its own: the pooled one
        may be serving the caller's own event handler (a policy result event
        fired from the bus), which would wait on itself.
        """
        from ..websocket_client import HomeAssistantWebSocketClient

        ws = HomeAssistantWebSocketClient(
            self.base_url, self.token, verify_ssl=self.verify_ssl
        )
        try:
            if not await ws.connect():
                return None
            reply = await ws.send_command("auth/current_user")
        except (HomeAssistantError, WebSocketException, OSError) as e:
            logger.debug(f"auth/current_user probe failed: {e}")
            return None
        finally:
            await ws.disconnect()
        user = reply.get("result")
        return user if isinstance(user, dict) else None

    async def _request(
        self, method: str, endpoint: str, **kwargs: Any
    ) -> dict[str, Any]:
        """Make authenticated request to Home Assistant API and parse JSON body.

        Args:
            method: HTTP method (GET, POST, etc.)
            endpoint: API endpoint (without /api prefix)
            **kwargs: Additional arguments for httpx request

        Returns:
            Response data as dictionary

        Raises:
            HomeAssistantConnectionError: Connection failed
            HomeAssistantAuthError: Authentication failed
            HomeAssistantAPIError: API error, or a GET reply that is not JSON
        """
        response = await self._raw_request(method, endpoint, **kwargs)
        try:
            result: dict[str, Any] = response.json()
            return result
        except ValueError as e:  # not JSON, or not UTF-8
            if method != "GET" or not response.content.strip():
                return {}  # empty body, or a write's reply: accepted, body unknown
            # A read's {} would pass as the entity's config (e.g. in a backup).
            raise HomeAssistantAPIError("GET reply is not JSON") from e

    async def _read(self, command: str, **fields: str) -> Any:
        """Core's answer to a WebSocket read, waited for up to ``timeout``."""
        return await self.run_ws_command(
            {"type": command, **fields, "_wait_timeout": self.timeout}
        )

    async def get_config(self) -> dict[str, Any]:
        """Get Home Assistant configuration."""
        logger.debug("Fetching Home Assistant configuration")
        config: dict[str, Any] = await self._read("get_config")
        return config

    async def get_states(self) -> list[dict[str, Any]]:
        """Get all entity states.

        A failed read raises: an empty list would pass as "no entities" to a
        caller that checks something against them.
        """
        logger.debug("Fetching all entity states")
        states: list[dict[str, Any]] = await self._read("get_states")
        return states

    async def get_entity_state(self, entity_id: str) -> dict[str, Any]:
        """
        Get specific entity state.

        Args:
            entity_id: Entity ID (e.g., 'light.living_room')

        Returns:
            Entity state data
        """
        logger.debug(f"Fetching state for entity: {entity_id}")
        return await self._request("GET", self.state_path(entity_id))

    async def test_connection(self) -> tuple[bool, str | None]:
        """
        Test connection to Home Assistant.

        Returns:
            tuple: (success, error_message)
        """
        try:
            config = await self.get_config()
            if config.get("location_name"):
                logger.info(
                    f"Successfully connected to Home Assistant: {config['location_name']}"
                )
                return True, None
            else:
                return False, "Invalid response from Home Assistant"
        except Exception as e:  # noqa: BLE001
            # Intentional broad-catch: is_connected() contract maps any failure
            # to (False, error_msg); styleguide § "broad except at top-level
            # setup/teardown handlers" applies (connection probe is the analog).
            logger.error(f"Failed to connect to Home Assistant: {e}")
            return False, str(e)

    async def run_ws_command(
        self,
        message: dict[str, Any],
        *,
        expected_error_codes: frozenset[str] = frozenset(),
        listen: float | None = None,
        connection_may_close: bool = False,
    ) -> Any:
        """Send a WebSocket command and return the ``result`` Core answers with.

        Core's refusal raises ``HomeAssistantCommandError`` with its code;
        see ``ws_command.send_ws_command``, also for the options.
        """
        return await send_ws_command(
            self,
            message,
            expected_error_codes=expected_error_codes,
            listen=listen,
            connection_may_close=connection_may_close,
        )

    async def collect_ws_command(
        self, message: dict[str, Any], listen: float
    ) -> dict[str, Any]:
        """Core's ``result`` beside the ``events`` of ``listen`` seconds; see
        ``ws_command.send_ws_command``."""
        collected: dict[str, Any] = await self.run_ws_command(message, listen=listen)
        return collected

    async def _registry_entry(
        self, domain: str, identifier: str
    ) -> dict[str, Any] | None:
        """The registry entry of ``<domain>.<id>``, None when the registry has
        none or Core refuses ``<domain>.<id>`` as an entity_id.

        Any other failure is no answer, and a guess could reach another object:
        it raises, except for a bare id that is a storage key, which names that
        object anyway. A dead transport propagates too, so a renamed object's
        update is not written under a guessed key (#1947).
        """
        bare_id = identifier.removeprefix(f"{domain}.")
        entity_id = f"{domain}.{bare_id}"
        answers = frozenset({"not_found", "invalid_format"})
        try:
            entry: dict[str, Any] | None = await self.run_ws_command(
                {"type": "config/entity_registry/get", "entity_id": entity_id},
                expected_error_codes=answers,
            )
        except HomeAssistantCommandError as refusal:
            if refusal.code in answers or (
                identifier == bare_id and await self._config_exists(domain, bare_id)
            ):
                return None
            raise refusal.reworded(
                f"Could not look up {entity_id}: {refusal}"
            ) from refusal
        return entry or {}

    @staticmethod
    def path_segment(value: str) -> str:
        """``value`` as one path segment, so a caller's id reaches no other endpoint:
        every reserved character encoded (``/``, ``?`` and ``#`` among them), and a
        bare ``.`` or ``..`` too, which the HTTP client resolves as a dot segment."""
        if value in (".", ".."):
            return value.replace(".", "%2E")
        return quote(value, safe="")

    @staticmethod
    def state_path(entity_id: str) -> str:
        """Core's state API path for ``entity_id``, kept to one segment."""
        return f"states/{RestTransport.path_segment(entity_id)}"

    @staticmethod
    def config_path(domain: str, key: str) -> str:
        """Core's config API path for ``key``, kept to one segment."""
        return f"config/{domain}/config/{RestTransport.path_segment(key)}"

    async def _config_exists(self, domain: str, storage_key: str) -> bool:
        """Whether Core's config API holds a ``domain`` config under ``storage_key``."""
        try:
            await self._request("GET", self.config_path(domain, storage_key))
        except HomeAssistantAPIError as e:
            if e.status_code == 404:
                return False
            raise
        return True
