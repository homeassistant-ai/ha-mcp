"""Service calls, the service list, events and the configuration check."""

import logging
from typing import Any

from ...error_wording import service_call_unauthorized
from ..exceptions import (
    HomeAssistantAdminRequiredError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
)
from ..service_identifiers import service_rest_path
from .transport import RestTransport

logger = logging.getLogger(__name__)


class ServicesMixin(RestTransport):
    """Service and event requests."""

    async def call_service(
        self,
        domain: str,
        service: str,
        data: dict[str, Any] | None = None,
        return_response: bool = False,
        *,
        connection_may_close: bool = False,
        answer: bool = False,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Call a Home Assistant service over WebSocket, as the frontend does.

        Core's refusal raises ``HomeAssistantCommandError`` with its code. With
        ``return_response``, a dict with the ``service_response``. WebSocket
        reports no changed states, so that list is empty. With ``answer``,
        Core's own answer instead: the call's ``context``, and the ``response``
        when one was asked for.
        ``connection_may_close``: see ``ws_command.send_ws_command``.
        """
        try:
            result = await self.run_ws_command(
                {
                    "type": "call_service",
                    "domain": domain,
                    "service": service,
                    "service_data": data or {},
                    "return_response": return_response,
                    "_wait_timeout": self.timeout,
                },
                connection_may_close=connection_may_close,
            )
        except HomeAssistantCommandError as refusal:
            if service_call_unauthorized(refusal.code, str(refusal)):
                raise HomeAssistantAdminRequiredError(
                    f"Service {domain}.{service} is admin-only in Home Assistant "
                    "and this token's user is not an administrator"
                ) from refusal
            raise
        if answer:
            return result or {}
        if return_response:
            return {
                "changed_states": [],
                "service_response": (result or {}).get("response"),
            }
        return []

    async def call_service_over_rest(
        self,
        domain: str,
        service: str,
        data: dict[str, Any] | None = None,
        return_response: bool = False,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Call a service over REST, which does two things WebSocket does not:
        report the changed states, and take more than 4 MB of data.

        A token that is not an administrator's goes over WebSocket: REST answers
        an admin-only service with a 401 that ``http.ban`` counts (#2546).
        """
        payload = data or {}

        if self._admin_route_refused or await self.token_is_admin() is False:
            return await self.call_service(domain, service, payload, return_response)
        if self._is_admin is True:
            return await self._post_service(domain, service, payload, return_response)
        # Admin status unknown: one REST call at a time, so a 401 for an
        # admin-only service latches before a second is sent.
        async with self._admin_route_lock:
            if not self._admin_route_refused:
                return await self._post_service(
                    domain, service, payload, return_response
                )
        return await self.call_service(domain, service, payload, return_response)

    async def _post_service(
        self,
        domain: str,
        service: str,
        payload: dict[str, Any],
        return_response: bool,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """POST the service call; on a 401 latch and retry it over WebSocket.

        A 401 means Home Assistant refused before running the service, so the
        WebSocket retry cannot apply it twice.
        """
        params = {}
        if return_response:
            params["return_response"] = "true"

        try:
            result = await self._request(
                "POST",
                service_rest_path(domain, service),
                json=payload,
                params=params if params else None,
            )
        except HomeAssistantAuthError:
            self._is_admin = None
            self._admin_route_refused = True
            return await self.call_service(domain, service, payload, return_response)

        # Core's {changed_states, service_response} envelope, or ``{}`` (non-JSON).
        if return_response:
            return result
        return result if isinstance(result, list) else []

    async def get_services(self) -> list[dict[str, Any]]:
        """Get all available services."""
        logger.debug("Fetching available services")
        services = await self._read("get_services")
        return [{"domain": k, "services": v} for k, v in services.items()]

    async def fire_event(
        self, event_type: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """
        Fire Home Assistant event.

        Args:
            event_type: Event type name
            data: Optional event data

        Returns:
            Event response
        """
        logger.debug(f"Firing event: {event_type}")

        payload = data or {}
        return await self._request("POST", f"/events/{event_type}", json=payload)

    async def check_config(self) -> dict[str, Any]:
        """Check Home Assistant configuration."""
        logger.debug("Checking configuration")
        return await self._request("POST", "/config/core/check_config")
