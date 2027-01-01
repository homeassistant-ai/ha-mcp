"""Build structured MCP error responses from Home Assistant client exceptions."""

from typing import Any

import httpx

from ._vendor.websockets.exceptions import WebSocketException
from .client.exceptions import (
    HomeAssistantAdminRequiredError,
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
    TemplateRenderTimeout,
)
from .client.rest.transport import NON_ADMIN_TOKEN_WARNING
from .errors import (
    ErrorCode,
    create_auth_error,
    create_connection_error,
    create_entity_not_found_error,
    create_error_response,
    create_timeout_error,
    create_validation_error,
)


def core_validation_errors(error: HomeAssistantAPIError) -> dict[str, Any]:
    """``{"errors": [...]}`` from a 400 whose body lists each error with its
    path, as Core's automation and script config views answer; empty
    otherwise."""
    body = error.response_data
    errors = body.get("errors") if isinstance(body, dict) else None
    return {"errors": errors} if isinstance(errors, list) else {}


def _classify_api_status(
    error: HomeAssistantAPIError,
    error_msg: str,
    context: dict[str, Any] | None,
) -> dict[str, Any]:
    """Classify HomeAssistantAPIError by HTTP status code."""
    match error.status_code:
        case 404:
            entity_id = context.get("entity_id") if context else None
            if entity_id:
                result = create_entity_not_found_error(entity_id, details=error_msg)
            else:
                result = create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND, error_msg, context=context
                )
        case 401 | 403:
            result = create_auth_error(error_msg, context=context)
        case 400:
            result = create_validation_error(
                error_msg, context={**(context or {}), **core_validation_errors(error)}
            )
        case _:
            result = create_error_response(
                ErrorCode.SERVICE_CALL_FAILED, error_msg, context=context
            )
    return result


def _request_timeout(
    error: Exception, context: dict[str, Any] | None
) -> dict[str, Any]:
    if isinstance(error, TemplateRenderTimeout):
        # The render's own wait ran out, not a request's: keep its message.
        return create_error_response(
            ErrorCode.TIMEOUT_OPERATION, str(error), context=context
        )
    timing = context or {}
    return create_timeout_error(
        timing.get("operation") or timing.get("command") or "request",
        timing.get("timeout_seconds", 30),
        details=str(error),
        context=context,
    )


def core_error_code(
    code: str | None,
    *,
    translation_domain: str | None = None,
    translation_key: str | None = None,
    entity_id: str | None = None,
) -> ErrorCode:
    """The HA-MCP code for Core's WebSocket error ``code``.

    Every ``invalid_<what>`` (``invalid_format``; ``invalid_info``, a registry
    refusing an update such as a rename into another domain; the recorder's
    ``invalid_start_time``), ``service_validation_error`` and ``not_supported``
    (e.g. ``todo/item/move`` on a list without reordering) refuse the caller's
    input. ``not_found`` and every ``<what>_not_found`` (Matter's
    ``node_not_found``) mark an item Core does not hold (e.g. a YAML-configured
    helper): a service when Core says so, an entity when ``entity_id`` names
    one. ``unauthorized`` is Core refusing the token's user, e.g. an admin-only
    command on a non-admin token. ``timeout`` is Core giving up on its own wait.
    Every other code, and none at all, is ``SERVICE_CALL_FAILED``. Assist
    pipeline runs spell their codes with hyphens (``pipeline-not-found``), read
    the same way.
    """
    code = code.replace("-", "_") if code is not None else None
    if code in ("service_validation_error", "not_supported") or (
        code is not None and code.startswith("invalid_")
    ):
        return ErrorCode.VALIDATION_INVALID_PARAMETER
    if code == "timeout":
        return ErrorCode.TIMEOUT_OPERATION
    if code == "not_found" and (
        translation_domain == "homeassistant" and translation_key == "service_not_found"
    ):
        return ErrorCode.SERVICE_NOT_FOUND
    if code == "not_found" and entity_id:
        return ErrorCode.ENTITY_NOT_FOUND
    if code is not None and (code == "not_found" or code.endswith("_not_found")):
        return ErrorCode.RESOURCE_NOT_FOUND
    if code == "unauthorized":
        return ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS
    return ErrorCode.SERVICE_CALL_FAILED


def _command_error_response(
    error: HomeAssistantCommandError, context: dict[str, Any] | None
) -> dict[str, Any]:
    """Translate a refusal Core sent, preserving native and caller context."""
    message = str(error)
    native = error.refusal_fields()
    code = native.pop("error_code")
    if code:
        native["ha_error_code"] = code
    context = {**(context or {}), **native}
    entity_id = context.get("entity_id")
    error_code = core_error_code(
        code,
        translation_domain=error.translation_domain,
        translation_key=error.translation_key,
        entity_id=entity_id if isinstance(entity_id, str) else None,
    )
    if error_code == ErrorCode.TIMEOUT_OPERATION:
        return _request_timeout(error, context)
    if error_code == ErrorCode.ENTITY_NOT_FOUND:
        return {
            **context,
            **create_entity_not_found_error(context["entity_id"], details=message),
        }
    return create_error_response(error_code, message, context=context)


def create_client_error_response(
    error: Exception, context: dict[str, Any] | None
) -> dict[str, Any]:
    """Build a tool error from the transport type or Home Assistant's response."""
    message = str(error)
    if isinstance(error, HomeAssistantConnectionError):
        if isinstance(error.__cause__, HomeAssistantAuthError):
            return create_client_error_response(error.__cause__, context)
        return create_connection_error(
            message, timeout=error.timed_out, context=context
        )
    if isinstance(error, HomeAssistantAdminRequiredError):
        result = create_error_response(
            ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS,
            message,
            suggestions=[
                "Use a long-lived access token from an administrator's profile",
                "Or, on the in-process server, use a token issued in the "
                + "integration's forms from the login of a local-only administrator account",
            ],
            context=context,
        )
        result["warnings"] = [NON_ADMIN_TOKEN_WARNING]
        return result
    if isinstance(error, HomeAssistantAuthError):
        return create_auth_error(message, context=context)
    if isinstance(error, HomeAssistantAPIError):
        return _classify_api_status(error, message, context)
    if isinstance(error, HomeAssistantCommandError):
        return _command_error_response(error, context)
    if isinstance(
        error, (TimeoutError, HomeAssistantCommandTimeout, TemplateRenderTimeout)
    ):
        return _request_timeout(error, context)
    # A socket that drops mid-write reaches a direct ``send_command`` caller raw.
    if isinstance(error, (ConnectionError, httpx.NetworkError, WebSocketException)):
        return create_connection_error(message, context=context)
    if isinstance(error, ValueError):
        return create_validation_error(message, context=context)
    return create_error_response(
        ErrorCode.INTERNAL_ERROR,
        "An unexpected error occurred",
        details=message,
        context=context,
    )
