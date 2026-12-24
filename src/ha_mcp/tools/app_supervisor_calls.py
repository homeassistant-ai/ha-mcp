"""Supervisor API calls for the app (add-on) tools.

App installs call Supervisor REST directly; every other install goes through
Core's ``supervisor/api`` WebSocket command. Both feed one retry and
error-normalization path.
"""

import asyncio
import logging
import re
import time
from typing import Any, NoReturn

import httpx

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from .._version import is_running_in_addon
from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..client.supervisor_client import make_supervisor_httpx_client
from ..error_wording import (
    has_command_failed_prefix,
    supervisor_invalid_options,
    supervisor_job_collision,
    supervisor_unserved_endpoint,
)
from ..errors import (
    ErrorCode,
    create_error_response,
    create_validation_error,
)
from ..redaction import redact_refused_options
from .addon_connection_hints import (
    add_supervisor_error_suggestions,
)
from .addon_ws_messages import (
    MAX_RESPONSE_SIZE,
)
from .helpers import (
    exception_to_structured_error,
    raise_tool_error,
)

logger = logging.getLogger(__name__)

# Supervisor is local to the app network, so connection acquisition should
# remain short even when an app operation needs a multi-minute response budget.
_SUPERVISOR_ACQUIRE_TIMEOUT = 10.0
_SUPERVISOR_RESPONSE_TRUNCATION_SUFFIX = (
    f"\n[Supervisor response truncated to {MAX_RESPONSE_SIZE // 1024} KiB]"
)


# The bounded window and backoff used to ride out Supervisor's per-job-group
# rejection (``error_wording.supervisor_job_collision``). See _supervisor_api_call.
_JOB_COLLISION_RETRY_WINDOW = 60.0
JOB_COLLISION_RETRY_INITIAL_DELAY = 1.0
JOB_COLLISION_RETRY_MAX_DELAY = 5.0
# Matches Supervisor's canonical app slug grammar. A whole-segment "." or
# ".." also matches that grammar, but is not a valid identifier here because
# an HTTP client can normalize it as path traversal.
_SUPERVISOR_SLUG_PATTERN = re.compile(r"[-_.A-Za-z0-9]+\Z")


def _validate_supervisor_slug(value: str, parameter: str = "slug") -> None:
    """Reject values that could escape a Supervisor path segment."""
    if value not in {".", ".."} and _SUPERVISOR_SLUG_PATTERN.fullmatch(value):
        return
    raise_tool_error(
        create_validation_error(
            f"{parameter!r} must be a valid Supervisor slug.",
            parameter=parameter,
            details=(
                "Use only ASCII letters, numbers, hyphens, underscores, and periods; "
                "the complete value cannot be '.' or '..'."
            ),
        )
    )


def _supervisor_rest_failure(
    response: httpx.Response,
    error: object,
    response_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize direct REST failure and retain 4xx/5xx status metadata."""
    error_text = str(error)
    result: dict[str, Any] = {"success": False, "error": error_text}
    if response.is_error:
        result["_status_code"] = response.status_code
        if response_data is not None:
            result["_response_data"] = response_data
        return result

    if not has_command_failed_prefix(error_text):
        result["error"] = f"Command failed: {error_text}"
    return result


def _supervisor_invalid_response(
    response: httpx.Response,
    error: object,
    endpoint: str,
    method: str,
) -> dict[str, Any]:
    """Classify a malformed direct response without replaying an accepted write."""
    verb = method.upper()
    if response.is_success and verb not in {"GET", "HEAD"}:
        _raise_supervisor_write_outcome_unknown(
            ErrorCode.SERVICE_CALL_FAILED,
            f"Supervisor API {verb} {endpoint} returned an invalid success response; "
            "the request outcome is unknown.",
            endpoint,
            verb,
        )
    return _supervisor_rest_failure(response, error)


def _bounded_supervisor_text(value: str) -> str:
    """Return model-safe Supervisor text, marking any truncation visibly."""
    if len(value) <= MAX_RESPONSE_SIZE:
        return value
    prefix_size = MAX_RESPONSE_SIZE - len(_SUPERVISOR_RESPONSE_TRUNCATION_SUFFIX)
    return value[:prefix_size] + _SUPERVISOR_RESPONSE_TRUNCATION_SUFFIX


def _bounded_supervisor_response_text(response: httpx.Response) -> str:
    """Return a model-safe Supervisor response body with visible truncation."""
    return _bounded_supervisor_text(response.text.strip())


def _normalize_supervisor_rest_response(
    response: httpx.Response,
    endpoint: str,
    method: str,
) -> dict[str, Any]:
    """Normalize a direct Supervisor response and retain write ambiguity."""
    verb = method.upper()
    write_outcome_unknown = verb not in {"GET", "HEAD"} and (
        300 <= response.status_code < 400 or response.status_code >= 500
    )
    if write_outcome_unknown:
        response_body = _bounded_supervisor_response_text(response)
        _raise_supervisor_write_outcome_unknown(
            ErrorCode.SERVICE_CALL_FAILED,
            f"Supervisor API {verb} {endpoint} returned HTTP "
            f"{response.status_code}; the request outcome is unknown.",
            endpoint,
            verb,
            status_code=response.status_code,
            response_body=response_body or None,
        )

    try:
        payload = response.json()
    except ValueError:
        body = _bounded_supervisor_response_text(response)
        error_message = (
            body or f"Supervisor returned invalid JSON (HTTP {response.status_code})"
        )
        return _supervisor_invalid_response(response, error_message, endpoint, method)

    if not isinstance(payload, dict):
        return _supervisor_invalid_response(
            response,
            f"Supervisor returned an invalid response: {payload!r}",
            endpoint,
            method,
        )
    result_marker = payload.get("result")
    valid_result_marker = isinstance(result_marker, str) and result_marker in {
        "ok",
        "error",
    }
    if response.is_success and not valid_result_marker:
        return _supervisor_invalid_response(
            response,
            f"Supervisor returned an invalid success response: {payload!r}",
            endpoint,
            method,
        )
    if response.is_error or result_marker != "ok":
        error = payload.get("message") or payload.get("error")
        fallback = f"Supervisor API call failed (HTTP {response.status_code})"
        return _supervisor_rest_failure(
            response, error or fallback, response_data=payload
        )
    return {"success": True, "result": payload.get("data", {})}


def _supervisor_unknown_outcome_suggestions(endpoint: str, method: str) -> list[str]:
    """Return verification guidance suited to the Supervisor operation."""
    action = endpoint.rstrip("/").rsplit("/", 1)[-1]
    if action == "stdin":
        return [
            "The input may have reached the app; do not send it again automatically",
            "Check the app's logs for whether it acted on the input",
        ]
    if action in {"restart", "rebuild"}:
        return [
            (
                f"The {action} request may have been accepted; do not replay it "
                "automatically"
            ),
            (
                f"Inspect Supervisor jobs and logs for {method} {endpoint} before "
                "deciding whether manual action is needed"
            ),
        ]
    return [
        (
            "The request may have been accepted; check the relevant durable state "
            "with ha_get_app before retrying"
        ),
        f"Check Supervisor jobs and logs for {method} {endpoint}",
    ]


def _raise_supervisor_write_outcome_unknown(
    code: ErrorCode,
    message: str,
    endpoint: str,
    method: str,
    *,
    status_code: int | None = None,
    response_body: str | None = None,
) -> NoReturn:
    """Report an inconclusive Supervisor write without implying replay is safe."""
    context: dict[str, Any] = {
        "endpoint": endpoint,
        "method": method,
        "outcome": "unknown",
    }
    if status_code is not None:
        context["status_code"] = status_code
    if response_body:
        context["response_body"] = response_body
    raise_tool_error(
        create_error_response(
            code,
            message,
            context=context,
            suggestions=_supervisor_unknown_outcome_suggestions(endpoint, method),
        )
    )


async def _supervisor_api_call_via_core(
    client: HomeAssistantClient,
    endpoint: str,
    method: str,
    wait_timeout: float,
    websocket_kwargs: dict[str, Any],
    refusal_expected: bool,
) -> dict[str, Any]:
    """Call Supervisor through Core and preserve ambiguous write outcomes.

    Returns the same ``success``/``result``/``error`` outcome as the app's own
    HTTP route (:func:`_normalize_supervisor_rest_response`).
    """
    verb = method.upper()
    try:
        result = await client.run_ws_command(
            {
                "type": "supervisor/api",
                "_wait_timeout": wait_timeout,
                **websocket_kwargs,
            },
            # Core's one code for whatever Supervisor refused or left unanswered.
            expected_error_codes=frozenset(
                {"unknown_error"} if refusal_expected else ()
            ),
        )
    except HomeAssistantCommandNotSent:
        # Nothing was sent (no client obtained, or the socket was not ready).
        raise
    except HomeAssistantConnectionError as exc:
        if verb in {"GET", "HEAD"}:
            raise
        timed_out = exc.timed_out
        code = ErrorCode.TIMEOUT_OPERATION if timed_out else ErrorCode.CONNECTION_FAILED
        _raise_supervisor_write_outcome_unknown(
            code,
            f"Home Assistant WebSocket returned no answer for Supervisor "
            f"{verb} {endpoint}; the request outcome is unknown: {exc}",
            endpoint,
            verb,
        )
    except HomeAssistantCommandError as refusal:
        # Core collapses every Supervisor exception to unknown_error. A blank
        # exception is indistinguishable from a lost write acknowledgement.
        if (
            verb not in {"GET", "HEAD"}
            and refusal.code == "unknown_error"
            and refusal.empty_error_message
        ):
            _raise_supervisor_write_outcome_unknown(
                ErrorCode.SERVICE_CALL_FAILED,
                f"Home Assistant Core returned a blank Supervisor bridge error for "
                f"{verb} {endpoint}; the request outcome is unknown.",
                endpoint,
                verb,
            )
        # The shape _normalize_supervisor_rest_response gives the app's own
        # HTTP route, so both transports share the retry and failure rules.
        refused = {"success": False, "error": str(refusal)}
        return {**refused, **refusal.refusal_fields()}
    return {"success": True, "result": result}


async def _supervisor_api_call_once(
    client: HomeAssistantClient,
    endpoint: str,
    method: str,
    data: dict[str, Any] | None,
    wait_timeout: float,
    websocket_kwargs: dict[str, Any],
    refusal_expected: bool,
) -> dict[str, Any]:
    """Call Supervisor through the transport allowed for this install mode."""
    if not is_running_in_addon():
        return await _supervisor_api_call_via_core(
            client,
            endpoint,
            method,
            wait_timeout,
            websocket_kwargs,
            refusal_expected,
        )

    request_kwargs: dict[str, Any] = {}
    if data is not None or method.upper() == "POST":
        # Supervisor's install/update/rebuild/uninstall handlers validate an
        # optional schema by parsing request.json(), so bodyless POST actions
        # must still carry an empty JSON object.
        request_kwargs["json"] = data or {}
    acquire_timeout = min(wait_timeout, _SUPERVISOR_ACQUIRE_TIMEOUT)
    transport_timeout = httpx.Timeout(
        wait_timeout,
        connect=acquire_timeout,
        pool=acquire_timeout,
    )
    try:
        async with make_supervisor_httpx_client(
            timeout=transport_timeout,
            verify=client.verify_ssl,
        ) as supervisor_client:
            response = await supervisor_client.request(
                method,
                endpoint,
                **request_kwargs,
            )
    except (httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        raise HomeAssistantConnectionError(
            f"Supervisor API {method.upper()} {endpoint} could not start before "
            f"the {acquire_timeout}s connection-acquisition timeout: {exc}"
        ) from exc
    except httpx.TimeoutException as exc:
        verb = method.upper()
        if verb in {"GET", "HEAD"}:
            raise HomeAssistantConnectionError(
                f"Supervisor API {verb} {endpoint} request timeout after "
                f"{wait_timeout}s"
            ) from exc
        _raise_supervisor_write_outcome_unknown(
            ErrorCode.TIMEOUT_OPERATION,
            f"Supervisor API {verb} {endpoint} timed out after {wait_timeout}s; "
            "the request outcome is unknown.",
            endpoint,
            verb,
        )
    except (httpx.RequestError, OSError) as exc:
        verb = method.upper()
        if verb not in {"GET", "HEAD"} and not isinstance(exc, httpx.ConnectError):
            _raise_supervisor_write_outcome_unknown(
                ErrorCode.CONNECTION_FAILED,
                f"Supervisor API {verb} {endpoint} transport failed; "
                f"the request outcome is unknown: {exc}",
                endpoint,
                verb,
            )
        raise HomeAssistantConnectionError(
            f"Failed to connect to Supervisor API {endpoint}: {exc}"
        ) from exc

    return _normalize_supervisor_rest_response(response, endpoint, method)


def _generic_supervisor_refusal(result: dict[str, Any]) -> bool:
    """Return whether Supervisor gave no native error key or Core discarded it."""
    if result.get("error_code") == "unknown_error":
        return True
    payload = result.get("_response_data")
    return (
        result.get("_status_code") == 400
        and isinstance(payload, dict)
        and payload.get("result") == "error"
        and not payload.get("error_key")
    )


def _raise_supervisor_api_failure(
    result: dict[str, Any],
    endpoint: str,
    method: str,
) -> NoReturn:
    """Raise the structured exception represented by a non-retryable result."""
    # Both transports land here, and both carry Supervisor's own text: the
    # direct REST payload and the message Core relays over the WebSocket
    # bridge. Bind the size once, where every failure passes.
    error_text = _bounded_supervisor_text(
        str(result.get("error", f"Supervisor API call failed: {endpoint}"))
    )
    status_code = result.get("_status_code")
    response_data = result.get("_response_data")
    key = response_data.get("error_key") if isinstance(response_data, dict) else None
    if (
        method == "POST"
        and endpoint == "/store/repositories"
        and status_code == 409
        and key == "store_repository_already_added_error"
    ):
        raise_tool_error(
            create_error_response(ErrorCode.RESOURCE_ALREADY_EXISTS, error_text)
        )
    # A change of options, or a start with the saved ones. The bridge strips
    # AppConfigurationInvalidError's key.
    if key == "app_configuration_invalid_error" or (
        _generic_supervisor_refusal(result) and supervisor_invalid_options(error_text)
    ):
        # Before anything logs it.
        error_text = redact_refused_options(error_text)
        if method == "POST" and re.fullmatch(r"/addons/[^/]+/options", endpoint):
            raise_tool_error(
                create_error_response(ErrorCode.VALIDATION_FAILED, error_text)
            )
    if status_code == 401:
        raise_tool_error(
            create_error_response(
                ErrorCode.AUTH_INVALID_TOKEN,
                f"{error_text}. Supervisor rejected the app's managed token.",
                context={"endpoint": endpoint, "status_code": 401},
                suggestions=[
                    "Restart the ha-mcp app to obtain a fresh Supervisor-managed token",
                    "Check Supervisor logs for token validation failures",
                ],
            )
        )
    if status_code == 404 or supervisor_unserved_endpoint(result):
        raise HomeAssistantAPIError(
            error_text,
            status_code=404,
            response_data=response_data if isinstance(response_data, dict) else None,
        )
    if status_code == 403:
        raise_tool_error(
            create_error_response(
                ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS,
                (
                    f"{error_text}. Supervisor denied the app request; HTTP 403 "
                    "can mean either token rejection or insufficient API role."
                ),
                context={"endpoint": endpoint, "status_code": 403},
                suggestions=[
                    "Restart the app to refresh its Supervisor-managed token",
                    "Check the ha-mcp app's hassio_api and hassio_role configuration",
                    "Check Supervisor logs for an invalid token or missing API permission",
                ],
            )
        )
    if isinstance(status_code, int) and not has_command_failed_prefix(error_text):
        error_text = f"Command failed: {error_text}"
    raise HomeAssistantCommandError(
        error_text,
        result.get("error_code") or key,  # Supervisor's own key
        translation_key=result.get("translation_key"),
        translation_domain=result.get("translation_domain"),
        translation_placeholders=result.get("translation_placeholders"),
        empty_error_message=bool(result.get("empty_error_message")),
    )


def _supervisor_result_mapping(
    result: dict[str, Any],
    endpoint: str,
    method: str,
) -> dict[str, Any]:
    """Require the mapping payload used by every supported Supervisor endpoint."""
    payload = result.get("result", {})
    if isinstance(payload, dict):
        return payload

    verb = method.upper()
    message = _bounded_supervisor_text(
        f"Supervisor API {verb} {endpoint} returned an invalid result payload: "
        f"{payload!r}"
    )
    if verb not in {"GET", "HEAD"}:
        _raise_supervisor_write_outcome_unknown(
            ErrorCode.SERVICE_CALL_FAILED,
            f"{message}; the request outcome is unknown.",
            endpoint,
            verb,
        )
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            message,
            context={"endpoint": endpoint, "method": verb},
        )
    )
    raise AssertionError("unreachable: raise_tool_error always raises")


async def _supervisor_api_call(
    client: HomeAssistantClient,
    endpoint: str,
    method: str = "GET",
    data: dict[str, Any] | None = None,
    timeout: int | None = None,
    refusal_expected: bool = False,
) -> dict[str, Any]:
    """Make a Supervisor API call through the supported install-mode transport.

    App (add-on) installs call Supervisor REST directly, over their socket if mounted.
    Other installs retain Home Assistant Core's ``supervisor/api`` WebSocket proxy.

    Args:
        client: Home Assistant client used for off-host WebSocket calls and
            as the TLS-verification source for direct REST.
        endpoint: Supervisor API endpoint (e.g., "/addons", "/addons/{slug}/info")
        method: HTTP method (default "GET")
        data: Optional request body data
        timeout: Optional timeout override
        refusal_expected: Log Supervisor's refusal at DEBUG, for a caller to
            whom it is an answer; a call that gets none is still an error.

    A transient Supervisor job-group collision is retried while the
    ``_JOB_COLLISION_RETRY_WINDOW`` deadline remains. Individual transport
    attempts retain their normal timeout, so total elapsed time can exceed it.

    Returns:
        ``{"success": True, "result": ...}``. Every failure raises — this
        never returns an error dict.
    """
    try:
        kwargs: dict[str, Any] = {"endpoint": endpoint, "method": method}
        if data is not None:
            kwargs["data"] = data
        # On the WebSocket route, ``timeout`` tells the Supervisor proxy how
        # long to wait on the underlying REST operation. On the direct route,
        # only the local httpx timeout is needed. In both cases it must outlast
        # a multi-minute app operation; the default local wait is only 30s.
        wait_timeout = 30.0
        if timeout is not None:
            kwargs["timeout"] = timeout
            wait_timeout = float(timeout) + 15.0

        # Non-app deployments, including embedded mode, use the shared pooled
        # Home Assistant Core WebSocket (issue #1813).
        # App installs call Supervisor REST directly because its app-to-Core
        # proxy rejects app-originated ``supervisor/api`` commands.
        # Both transports feed the common retry and error-normalization path:
        # direct 4xx/5xx responses retain status metadata, while WebSocket
        # failures carry Core's code, with Supervisor's own text behind it.
        #
        # Supervisor serialises jobs per app job group and rejects a
        # state-changing call while a still-settling job (a watchdog restart,
        # a prior start/stop, or a store reload) holds that group. The rejection
        # happens before the job body runs, so retrying cannot double-execute.
        # Each collision response checks the shared retry deadline before
        # backing off. Individual attempts retain their transport timeout, so
        # the final retry and total elapsed time may extend past that window.
        # Any other failure raises immediately.
        deadline = time.monotonic() + _JOB_COLLISION_RETRY_WINDOW
        delay = JOB_COLLISION_RETRY_INITIAL_DELAY
        attempts = 0
        while True:
            attempts += 1
            result = await _supervisor_api_call_once(
                client,
                endpoint,
                method,
                data,
                wait_timeout,
                kwargs,
                refusal_expected,
            )

            if result.get("success"):
                return {
                    "success": True,
                    "result": _supervisor_result_mapping(result, endpoint, method),
                }

            error_text = str(
                result.get("error", f"Supervisor API call failed: {endpoint}")
            )
            # JobGroupExecutionLimitExceeded has no error_key. A specific
            # refusal (including authentication) always wins over the wording.
            if not _generic_supervisor_refusal(result) or not supervisor_job_collision(
                error_text
            ):
                _raise_supervisor_api_failure(result, endpoint, method.upper())

            # The collision test runs on the raw text; everything below reports
            # it, so bind the size once the classification is settled.
            error_text = _bounded_supervisor_text(error_text)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # The retry budget is exhausted; the group may be stuck or
                # legitimately occupied by a long-running operation. Raise a
                # ToolError here so the caller gets guidance about the busy
                # job instead of the generic connectivity suggestion attached
                # to other failures.
                waited = _JOB_COLLISION_RETRY_WINDOW - remaining
                logger.warning(
                    "Supervisor job group still busy on %s after %.0fs "
                    "(%d attempts); giving up: %s",
                    endpoint,
                    waited,
                    attempts,
                    error_text,
                )
                raise_tool_error(
                    create_error_response(
                        ErrorCode.SERVICE_CALL_FAILED,
                        error_text,
                        context={
                            "endpoint": endpoint,
                            "attempts": attempts,
                            "waited_seconds": round(waited, 1),
                        },
                        suggestions=[
                            (
                                "Another job has held this app (add-on)'s job group for "
                                f"over {_JOB_COLLISION_RETRY_WINDOW:.0f}s — check "
                                "Supervisor logs for a stuck or long-running job"
                            ),
                            (
                                "Retry once the in-flight app operation "
                                "(install, update, restart or backup) finishes"
                            ),
                        ],
                    )
                )

            logger.info(
                "Supervisor job-group collision on %s; retrying in %.1fs (%s)",
                endpoint,
                delay,
                error_text,
            )
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2, JOB_COLLISION_RETRY_MAX_DELAY)

    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        # Core relays a request Supervisor did not answer as a blank refusal.
        refused = isinstance(
            e, HomeAssistantCommandError | HomeAssistantAPIError
        ) and not getattr(e, "empty_error_message", False)
        logger.log(
            logging.DEBUG if refused and refusal_expected else logging.ERROR,
            f"Error calling Supervisor API {endpoint}: {e}",
        )
        error_response = exception_to_structured_error(
            e,
            context={
                "endpoint": endpoint,
                "operation": f"Supervisor API {endpoint}",
                "timeout_seconds": wait_timeout,
            },
            raise_error=False,
        )
        add_supervisor_error_suggestions(error_response["error"])
        raise_tool_error(error_response)
        return None  # unreachable: raise_tool_error always raises
