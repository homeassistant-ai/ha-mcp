"""
Service call and device operation tools for Home Assistant MCP server.

This module provides service execution and WebSocket-enabled operation monitoring tools.
"""

import logging
from typing import Annotated, Any, NoReturn, cast

import httpx
from pydantic import Field, SkipValidation

from ha_mcp._vendor.fastmcp import Context
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..client.service_identifiers import service_identifier_errors
from ..client.websocket_client import get_websocket_client
from ..errors import (
    ErrorCode,
    create_entity_not_found_error,
    create_entity_unavailable_after_dispatch_error,
    create_error_response,
    create_validation_error,
)
from ..read_only import WS_READS, require_write_access
from ..visibility.gate import load_service_target_hidden
from .backup_access import guard_snapshot_route
from .coercion import JSON_STRING_COERCION, parse_string_list_param
from .component_advice import raise_component_unusable
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
    raise_malformed_reply,
)
from .config_entry_flow import is_component_domain
from .event_call import EventCallMixin
from .helpers import (
    _parse_json_dict_param,
    build_service_suggestions,
    exception_to_structured_error,
    log_tool_usage,
    raise_core_refusal,
    raise_tool_error,
    register_tool_methods,
)
from .integration_ws_commands import (
    raise_unanswered,
    refuse_gated_service,
    refuse_ws_command,
    released_command_warnings,
)
from .response_helpers import compact_service_result, project_entity_record
from .service_batch import (
    BulkControlOperation,
    dispatch_operations,
    reject_service_params_beside_operations,
)
from .service_response import (
    COMPONENT_RESPONSE_UNCONFIRMED_WARNING,
    SERVICE_FAILED_AFTER_DISPATCH_HINT,
    response_call_failed_hint,
    split_return_response_envelope,
)
from .service_target import (
    TARGET_SCOPE_MEMBERS,
    ResolvedTarget,
    entity_id_values,
    filter_hidden_entities,
    resolve_target,
    target_selection_from_args,
    verify_explicit_entities,
)
from .tool_hints import read_only_hints, write_hints
from .util_helpers import (
    _SERVICE_TO_STATE,
    is_single_entity_target,
    merge_visibility_warnings,
)
from .ws_waiters import wait_for_state_change

# The component command that calls Core's ``homeassistant__call_action`` tool
# and returns its answer with the context id of the dispatched event.
WS_CALL_ACTION = "ha_mcp_tools/call_action"


class _AmbiguousDispatch:
    """Sentinel type for a post-send-ambiguous component write (see below)."""


# Returned by ``_call_action_via_component`` when the component frame was SENT but
# its response/confirmation never arrived (a response-wait timeout or a post-send
# transport drop): the write MAY have landed, so the caller reports it as ``partial``
# and MUST NOT re-POST via the legacy path (D9 at-most-once — an ambiguous post-send
# outcome is never retried). Distinct from ``None`` (the component provably never
# dispatched → a safe legacy first fire).
_COMPONENT_DISPATCH_AMBIGUOUS = _AmbiguousDispatch()


logger = logging.getLogger(__name__)

# Services that produce observable state changes on entities
_STATE_CHANGING_SERVICES = {
    "turn_on",
    "turn_off",
    "toggle",
    "open",
    "close",
    "lock",
    "unlock",
    "set_temperature",
    "set_hvac_mode",
    "set_fan_mode",
    # fan.set_speed was removed in the HA percentage migration (gone in 2026.6);
    # its state-changing successors are set_percentage / set_preset_mode.
    "set_percentage",
    "set_preset_mode",
    "select_option",
    "set_value",
    "set_datetime",
    "set_cover_position",
    "set_position",
    "play_media",
    "media_play",
    "media_pause",
    "media_stop",
}

# Domains where a service call does not move the TARGET entity's own primary
# state to a value the verifier can wait for. ``scene`` belongs here with
# ``automation``/``script``: activating a scene changes the member entities,
# but the scene entity's own state is a last-activated timestamp that never
# becomes "on"/"off" — so waiting for ``turn_on`` -> "on" always times out and
# only appends a spurious "could not be verified" warning (~10s wasted).
_NON_STATE_CHANGING_DOMAINS = {
    "automation",
    "script",
    "scene",
    "homeassistant",
    "notify",
    "tts",
    "persistent_notification",
    "logbook",
    "system_log",
}

#: How long a single service call waits for its target to confirm the change,
#: on the component path and the legacy one alike.
CONFIRMATION_TIMEOUT_S = 10.0

# ``_SERVICE_TO_STATE`` (the service -> expected primary-state map) is the single
# source of truth in ``util_helpers`` — imported above and shared with the bulk
# consumer (``device_control``) so both write paths hand the component the same
# confirmation hint.


class ServiceTools(EventCallMixin):
    """Service call and device operation tools for Home Assistant."""

    def __init__(self, client: HomeAssistantClient, device_tools: Any) -> None:
        self._client = client
        self._device_tools = device_tools

    @staticmethod
    def _parse_service_data(
        data: str | dict[str, Any] | None,
        entity_id: str | None,
    ) -> dict[str, Any]:
        """Parse and validate the data parameter into a service_data dict."""
        service_data: dict[str, Any] = (
            _parse_json_dict_param(
                data, type_error_message="Data parameter must be a JSON object"
            )
            or {}
        )
        if entity_id:
            service_data["entity_id"] = entity_id
        return service_data

    @staticmethod
    def _validate_service_call_params(
        domain: str | None, service: str | None
    ) -> tuple[str, str]:
        """Require valid service identifiers and enforce component and backup controls."""
        # Only the dedicated wrappers inject the component's required caller token.
        if is_component_domain(domain):
            raise_tool_error(
                create_validation_error(
                    (
                        "ha_call_service cannot invoke services in the "
                        "'ha_mcp_tools' domain. Use the dedicated MCP tool "
                        "instead: ha_list_files, ha_read_file, ha_write_file, "
                        "ha_delete_file, or ha_config_set_yaml."
                    ),
                    parameter="domain",
                )
            )
        guard_snapshot_route(domain=domain, service=service)
        errors = service_identifier_errors(domain, service, require_exact_case=True)
        if errors:
            message = ", ".join(f"{key} {reason}" for key, reason in errors.items())
            if not domain or not service:
                message = f"domain and service are required for a service call ({message}). To send a WebSocket command, pass ws_command."
            raise_tool_error(
                create_validation_error(
                    message,
                    parameter=next(iter(errors)),
                    context={"parameters": errors},
                )
            )
        assert domain is not None and service is not None
        refuse_gated_service(domain, service)
        return domain, service

    @staticmethod
    def _reject_incompatible_ws_params(
        entity_id: str | None,
        target: dict[str, Any] | None,
        return_response: bool,
        verbose: bool,
        result_fields: str | list[str] | None,
        result_attribute_keys: str | list[str] | None,
    ) -> None:
        """Reject service-mode-only params when the ws_command escape hatch is used.

        These shape a registered-service call and have no meaning for a raw
        WebSocket command; silently ignoring them would be a confusing no-op, so
        (mirroring the domain/service "not both" guard) they must be omitted.
        """
        offenders = [
            name
            for name, is_set in (
                ("entity_id", entity_id is not None),
                ("target", target is not None),
                ("return_response", return_response),
                ("verbose", verbose),
                ("result_fields", result_fields is not None),
                ("result_attribute_keys", result_attribute_keys is not None),
            )
            if is_set
        ]
        if offenders:
            raise_tool_error(
                create_validation_error(
                    "These parameters apply only to service calls and must be "
                    f"omitted when ws_command is set: {', '.join(offenders)}.",
                    parameter="ws_command",
                )
            )

    @staticmethod
    def _parse_result_projection_params(
        result_fields: str | list[str] | None,
        result_attribute_keys: str | list[str] | None,
    ) -> tuple[list[str] | None, list[str] | None]:
        """Parse and validate result_fields / result_attribute_keys into lists.

        Raises a structured VALIDATION_INVALID_PARAMETER ToolError on malformed
        input for either parameter.
        """
        try:
            parsed_result_fields = parse_string_list_param(
                result_fields, "result_fields", allow_csv=True
            )
        except ValueError as e:
            raise_tool_error(create_validation_error(str(e), parameter="result_fields"))
        try:
            parsed_result_attribute_keys = parse_string_list_param(
                result_attribute_keys, "result_attribute_keys", allow_csv=True
            )
        except ValueError as e:
            raise_tool_error(
                create_validation_error(str(e), parameter="result_attribute_keys")
            )
        return parsed_result_fields, parsed_result_attribute_keys

    @staticmethod
    def _build_timeout_response(
        domain: str,
        service: str,
        entity_id: str | None,
        data: str | dict[str, Any] | None,
        *,
        return_response: bool = False,
    ) -> dict[str, Any]:
        """Build a partial-success response for service call timeouts.

        When ``return_response`` was requested the key is emitted here too, so a
        caller never has to branch on whether the key exists: every successful
        reply carries it. It is necessarily null — the reply never arrived — and
        that null proves nothing about what the service returned, so it comes
        with the same ambiguity warning the component's unconfirmed path uses.
        """
        response: dict[str, Any] = {
            "success": True,
            "partial": True,
            "domain": domain,
            "service": service,
            "entity_id": entity_id,
            "parameters": data,
            "message": (
                f"Service {domain}.{service} was dispatched but Home Assistant "
                f"did not respond within the timeout period. The operation is likely "
                f"still running in the background."
            ),
            "warnings": [
                "Response timed out. This is normal for long-running services "
                f"like updates or firmware installs. Use ha_get_state('{entity_id}') "
                "to check the current status."
                if entity_id
                else "Response timed out. This is normal for long-running services. "
                "The service was dispatched and may still be executing."
            ],
        }
        if return_response:
            response["service_response"] = None
            response["warnings"].append(COMPONENT_RESPONSE_UNCONFIRMED_WARNING)
        return response

    async def _validate_entity_before_wait(self, entity_id: str | None) -> str | None:
        """Fetch entity_id's pre-call state, failing fast on a settled bad target.

        ``entity_id`` stays optional in the signature to match the caller's
        own ``str | None`` (a service call may target zero entities); the
        one current call site only reaches this when ``should_wait`` (which
        embeds an ``entity_id is not None`` check among several AND-ed
        conditions) is true, so ``entity_id`` is always real there in
        practice -- but that invariant lives in a boolean a few lines away,
        not in a form the type checker can see through. Narrowing here
        instead of trusting the caller keeps ``get_entity_state`` (which
        genuinely requires a ``str``) honestly typed.

        A clean 404 (the entity does not exist) settles the question with
        certainty before any service dispatch or 10s state-change wait, so
        raise immediately instead of silently degrading into a wait that can
        never confirm. Any other fetch failure is NOT conclusive -- it
        returns ``None`` and lets the call proceed as before, since the
        entity may well exist and this could be a transient blip.

        Deliberately NOT fast-failed here: a fetched ``"unavailable"``
        state. Unlike a 404, it does not prove the target can never respond
        -- dispatching the service is exactly what can reconnect it (e.g. a
        device that wakes on the very command being sent), and failing here
        would mean that command never reaches Home Assistant at all. The
        entity's initial state is still returned so ``_verify_state_change``
        can classify a genuine confirmation lapse as ENTITY_UNAVAILABLE only
        if a live re-check shows it is STILL unavailable afterward -- mirrors
        the component path's post-dispatch-state check.

        A comma-separated ``entity_id`` ("light.a,light.b") or a Home
        Assistant magic broadcast target (``entity_id="all"`` /
        ``ENTITY_MATCH_ALL``, or ``"none"``) is a valid target for the
        service-call payload, but the single-entity ``/api/states/<id>``
        endpoint has no way to resolve either -- a 404 there proves nothing
        about whether the underlying call can succeed, so the fast-fail is
        skipped entirely for one (see ``is_single_entity_target``).
        """
        if entity_id is None:
            return None
        is_single_target = is_single_entity_target(entity_id)
        try:
            state_data = await self._client.get_entity_state(entity_id)
        except HomeAssistantAPIError as e:
            if is_single_target and e.status_code == 404:
                raise_tool_error(create_entity_not_found_error(entity_id))
            logger.debug(
                f"Could not fetch initial state for {entity_id}: {e} — state verification may be degraded"
            )
            return None
        except Exception as e:  # noqa: BLE001
            logger.debug(
                f"Could not fetch initial state for {entity_id}: {e} — state verification may be degraded"
            )
            return None

        return state_data.get("state") if state_data else None

    async def _verify_state_change(
        self,
        entity_id: str,
        service: str,
        initial_state: str | None,
        response: dict[str, Any],
    ) -> None:
        """Wait for and verify entity state change after a service call, updating response in place.

        An entity that was ``"unavailable"`` at dispatch time was NOT failed
        fast (see ``_validate_entity_before_wait``) -- it may have reconnected
        once the command actually reached it. Only once the wait genuinely
        lapses does a fresh live re-check decide whether it's still
        unavailable (report the precise ``ENTITY_UNAVAILABLE``) or reconnected
        to some state other than the hint (leave the existing generic
        partial/timeout wording) -- mirrors the component path's
        post-dispatch-state check.
        """
        try:
            expected = _SERVICE_TO_STATE.get(service)
            new_state = await wait_for_state_change(
                self._client,
                entity_id,
                expected_state=expected,
                initial_state=initial_state,
                timeout=CONFIRMATION_TIMEOUT_S,
            )
            if new_state:
                response["verified_state"] = new_state.get("state")
                return
            if initial_state == "unavailable" and await self._still_unavailable(
                entity_id
            ):
                raise_tool_error(
                    create_entity_unavailable_after_dispatch_error(entity_id)
                )
            response.setdefault("warnings", []).append(
                "Service executed but state change could not be verified within timeout."
            )
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            response.setdefault("warnings", []).append(
                f"Service executed but state verification failed: {e}"
            )

    async def _still_unavailable(self, entity_id: str) -> bool:
        """Live re-check: True only when a successful fetch explicitly shows
        ``"unavailable"``.

        A 404 here means the entity was REMOVED since the initial fetch — a
        more specific outcome than "still unavailable", so it raises
        ENTITY_NOT_FOUND directly rather than being folded into it. Any other
        fetch failure (network blip, an expired token surfacing as
        ``HomeAssistantAuthError`` -- a sibling of ``HomeAssistantAPIError``,
        not a subclass, so it lands in the generic branch below) or a
        response with no usable ``state`` is inconclusive, not proof either
        way, so it returns ``False`` and lets the caller fall through to the
        generic verification-failed wording instead of confidently asserting
        an unproven "still unavailable". Logged at WARNING (matching the
        sibling re-check in ``_validate_entity_before_wait`` and
        ``wait_for_state_change`` in ws_waiters.py) so an operational
        failure here -- an expired token, in particular -- leaves a
        server-side trace instead of silently reading as a generic timeout.
        """
        try:
            current = await self._client.get_entity_state(entity_id)
        except HomeAssistantAPIError as e:
            if e.status_code == 404:
                raise_tool_error(create_entity_not_found_error(entity_id))
            logger.warning(
                f"Post-timeout unavailable re-check for {entity_id} failed: {e} — treating as inconclusive"
            )
            return False
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"Post-timeout unavailable re-check for {entity_id} failed: {e} — treating as inconclusive"
            )
            return False
        return isinstance(current, dict) and current.get("state") == "unavailable"

    @staticmethod
    def _project_service_result(
        result: list[dict[str, Any]],
        *,
        entity_id: str | None,
        verbose: bool,
        fields: list[str] | None,
        attribute_keys: list[str] | None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Apply compact / explicit projection to a service-call ``result``.

        Issue #1446. Precedence:

        - ``verbose=True``: bypass every transformation; return ``result`` as-is.
          (``result`` here is always changed-state records, never an envelope:
          the legacy path splits the envelope off before calling this — see
          ``split_return_response_envelope`` — and the component path passes
          transition ``new_state``s, which are never enveloped to begin with.)
        - Explicit ``fields`` or ``attribute_keys``: apply per-record projection
          via ``project_entity_record`` to every record. No compaction; this is
          the power-user path.
        - Default: apply ``compact_service_result`` (filter to ``entity_id``
          record when single string, drop top-level metadata + heavy lists).

        Returns ``(projected, warnings)``. ``warnings`` collects per-record
        typo-guard diagnostics from ``project_entity_record`` (e.g. all-empty
        ``attribute_keys`` filter) — deduplicated so an N-record list with the
        same typo doesn't emit N copies of the same warning.
        """
        if verbose:
            return result, []
        if fields is None and attribute_keys is None:
            return compact_service_result(result, entity_id), []
        warnings: list[str] = []
        # ``result_attribute_keys`` only takes effect when ``attributes`` is in
        # the projected ``result_fields`` (or ``result_fields`` is None). Surface
        # a warning rather than silently ignoring the parameter — mirrors
        # ha_get_state's attribute_keys_no_effect handling.
        if (
            attribute_keys is not None
            and fields is not None
            and "attributes" not in fields
        ):
            warnings.append(
                "result_attribute_keys was ignored because 'attributes' is not "
                "in result_fields. Add 'attributes' to result_fields (or omit "
                "result_fields) to apply result_attribute_keys."
            )
        projected: list[dict[str, Any]] = []
        seen_warnings: set[str] = set()
        for record in result:
            new_record, warn = project_entity_record(record, fields, attribute_keys)
            projected.append(new_record)
            if warn and warn not in seen_warnings:
                seen_warnings.add(warn)
                warnings.append(warn)
        return projected, warnings

    def _handle_connection_error(
        self,
        error: HomeAssistantConnectionError,
        *,
        domain: str,
        service: str,
        entity_id: str | None,
        data: str | dict[str, Any] | None,
        return_response: bool = False,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        """Handle a HomeAssistantConnectionError raised while calling a service.

        A connect timeout before the POST is sent is a structured failure, not
        a dispatched write. A read timeout after a sent POST is partial
        success, and keeps the target-resolution warnings.
        """
        unsent: HomeAssistantCommandNotSent | None = None
        if isinstance(error, HomeAssistantCommandNotSent):
            unsent = error
        elif isinstance(error.__cause__, httpx.ConnectTimeout):
            unsent = HomeAssistantCommandNotSent(
                f"Request timeout before send: {error.__cause__}"
            )
            unsent.__cause__ = error.__cause__
        if unsent is not None:
            exception_to_structured_error(
                unsent,
                context={
                    "domain": domain,
                    "service": service,
                    "entity_id": entity_id,
                },
                suggestions=build_service_suggestions(domain, service, entity_id),
            )
            return None  # unreachable: exception_to_structured_error always raises
        if isinstance(error.__cause__, httpx.TimeoutException):
            response = self._build_timeout_response(
                domain, service, entity_id, data, return_response=return_response
            )
            return merge_visibility_warnings(response, list(warnings or []))
        # Non-timeout connection errors are real failures
        exception_to_structured_error(
            error,
            context={
                "domain": domain,
                "service": service,
                "entity_id": entity_id,
            },
            suggestions=build_service_suggestions(domain, service, entity_id),
        )
        return None  # unreachable: exception_to_structured_error always raises

    @staticmethod
    def _raise_unexpected_call_service_error(
        error: Exception,
        *,
        domain: str,
        service: str,
        entity_id: str | None,
        hint: str | None = None,
    ) -> NoReturn:
        """Raise a structured ToolError for an unexpected ha_call_service failure;
        ``hint`` leads the suggestions when the service may have run."""
        suggestions = build_service_suggestions(domain, service, entity_id)
        if hint:
            suggestions.insert(0, hint)
        exception_to_structured_error(
            error,
            context={
                "domain": domain,
                "service": service,
                "entity_id": entity_id,
            },
            suggestions=suggestions,
        )

    async def _send_ws_command_mapped(
        self, command_type: str, command_params: dict[str, Any]
    ) -> dict[str, Any]:
        """Send an arbitrary WS command, mapping a dead transport to ToolError.

        The ws_command branch returns before ``ha_call_service``'s own try
        block, so without this a transport failure raised by
        ``send_websocket_message`` (#1947) would escape the tool unstructured.
        """
        try:
            # listen=0 releases a subscription the command opened.
            result: dict[str, Any] = await self._client.send_websocket_message(
                {"type": command_type, **command_params}, listen=0
            )
            return result
        except ToolError:
            raise
        except Exception as e:
            if isinstance(e, HomeAssistantConnectionError) and not isinstance(
                e, HomeAssistantCommandNotSent
            ):  # sent, but no answer
                raise_unanswered(
                    command_type,
                    e,
                    read=command_type in WS_READS,
                    context={"ws_command": command_type},
                    hint="A radio command that answers once its work is done "
                    "takes ha_manage_radio(timeout=<seconds>)",
                )
            exception_to_structured_error(
                e,
                context={"ws_command": command_type},
                suggestions=[
                    "Check the Home Assistant connection",
                    "Retry once the WebSocket link is back",
                ],
            )
            raise  # unreachable: exception_to_structured_error always raises

    async def _call_ws_command(
        self,
        ws_command: str,
        data: str | dict[str, Any] | None,
        *,
        domain: str | None,
        service: str | None,
    ) -> dict[str, Any]:
        """Send a WebSocket command via ha_call_service's escape hatch.

        Reaches Home Assistant WebSocket commands that are not registered
        services. The events a command sends before its answer come back; a
        subscription it still holds is released, and Core's answer to the
        release decides the warning.
        """
        command_type = ws_command.strip()
        if domain is not None or service is not None:
            raise_tool_error(
                create_validation_error(
                    "Provide either domain + service (a registered service call) "
                    "OR ws_command (a raw WebSocket command), not both.",
                    parameter="ws_command",
                )
            )
        if not command_type:
            raise_tool_error(
                create_validation_error(
                    "ws_command must be a non-empty WebSocket command type "
                    "(the message's 'type' field).",
                    parameter="ws_command",
                )
            )
        command_params = (
            _parse_json_dict_param(
                data, type_error_message="ws_command data must be a JSON object"
            )
            or {}
        )
        refuse_ws_command(command_type, command_params)
        # send_websocket_message returns a {"success": ...} dict for anything
        # HA answered with, which the result-shape check below turns into a
        # structured error. A dead transport raises instead (#1947), and this
        # branch runs BEFORE ha_call_service's own try block, so the mapping
        # has to happen here or the exception escapes the tool unstructured.
        result = await self._send_ws_command_mapped(command_type, command_params)

        if not isinstance(result, dict) or not result.get("success", False):
            error_msg = (
                result.get("error") if isinstance(result, dict) else None
            ) or "WebSocket command failed"
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    str(error_msg),
                    context={"ws_command": command_type},
                    suggestions=[
                        "Verify the command type and the parameters it requires",
                        "Confirm the target still exists",
                    ],
                )
            )

        out: dict[str, Any] = {
            "success": True,
            "ws_command": command_type,
            "parameters": command_params or None,
            "result": result.get("result"),
            "message": f"Successfully executed WebSocket command '{command_type}'",
        }
        if result.get("events"):
            out["events"] = result["events"]
        if warnings := released_command_warnings(command_type, result):
            out["warnings"] = warnings
        return out

    @staticmethod
    def _display_entity_id(
        resolved: ResolvedTarget, original: str | None
    ) -> str | None:
        """The entity ID(s) the tool reports for a resolved target."""
        if len(resolved.effective) == 1:
            return resolved.effective[0]
        if resolved.effective:
            return ",".join(resolved.effective)
        return original

    async def _send_action_command(self, params: dict[str, Any]) -> tuple[str, Any]:
        """Send one call_action frame, classifying failures by send boundary."""
        try:
            ws = await get_websocket_client(
                url=self._client.base_url,
                token=self._client.token,
                verify_ssl=getattr(self._client, "verify_ssl", None),
            )
        except Exception as exc:  # noqa: BLE001
            return "not_sent", exc
        try:
            return "raw", await ws.send_command(WS_CALL_ACTION, **params)
        except HomeAssistantCommandNotSent as exc:
            return "not_sent", exc
        except HomeAssistantCommandError as exc:
            return (
                ("unknown_command", exc)
                if is_unknown_command(exc)
                else ("refused", exc)
            )
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "%s post-send timeout/drop; outcome unknown (not retried): %r",
                WS_CALL_ACTION,
                exc,
            )
            return "ambiguous", None

    def _handle_action_send_failure(
        self,
        status: str,
        payload: Any,
        *,
        caps: Any,
        legacy_allowed: bool,
        without: str,
    ) -> None:
        """Map a failed/refused call_action frame, or return None to fall back."""
        if status == "unknown_command":
            invalidate_caps(self._client)
        if status == "refused":
            # The frame reached Core and was refused: never retry it on REST.
            reply = (
                {"error": str(payload), **payload.refusal_fields()}
                if isinstance(payload, HomeAssistantCommandError)
                else {"error": str(payload)}
            )
            raise_core_refusal(
                WS_CALL_ACTION,
                reply,
                {"component_path": WS_CALL_ACTION},
                suggestions=[SERVICE_FAILED_AFTER_DISPATCH_HINT],
            )
        component_failed(WS_CALL_ACTION, f"not sent: {payload!r}", payload)
        if legacy_allowed:
            return
        raise_component_unusable(caps, without)

    async def _call_action_via_component(
        self,
        *,
        action: str,
        target: dict[str, Any] | None,
        data: dict[str, Any] | None,
        legacy_allowed: bool,
        without: str,
    ) -> dict[str, Any] | _AmbiguousDispatch | None:
        """Call Core's ``homeassistant__call_action`` through the component.

        Returns the component's ``{ok, answer, context_id}``; ``None`` only when
        ``legacy_allowed`` and the frame was provably not sent or refused as an
        unknown command (the frozen plain-call route). A post-send timeout or
        drop returns the ambiguous sentinel and is never retried.
        """
        caps = await get_component_caps(self._client)
        if not component_supports(caps, "call_action"):
            if legacy_allowed:
                return None
            raise_component_unusable(caps, without)
        params: dict[str, Any] = {"action": action}
        if target is not None:
            params["target"] = target
        if data:
            params["data"] = data
        status, payload = await self._send_action_command(params)
        if status == "ambiguous":
            return _COMPONENT_DISPATCH_AMBIGUOUS
        if status != "raw":
            self._handle_action_send_failure(
                status,
                payload,
                caps=caps,
                legacy_allowed=legacy_allowed,
                without=without,
            )
            return None
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            raise_malformed_reply(WS_CALL_ACTION, "answered without a usable result")
        answer = result.get("answer")
        return {
            "ok": result["ok"],
            "answer": answer if isinstance(answer, dict) else {"error": str(answer)},
            "context_id": result.get("context_id"),
        }

    @staticmethod
    def _core_action_error_response(
        result: dict[str, Any],
        *,
        domain: str,
        service: str,
        entity_id: str | None,
        target: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Structured error for Core's refusal, keeping Core's message."""
        answer = result.get("answer") or {}
        message = (
            answer.get("error_text")
            or answer.get("error")
            or str(answer)
            or "Unknown error"
        )
        context: dict[str, Any] = {"domain": domain, "service": service}
        if entity_id:
            context["entity_id"] = entity_id
        if target is not None:
            context["target"] = target
        context_id = result.get("context_id")
        if context_id:
            context["context_id"] = context_id
            context["context"] = {"id": context_id}
        response = create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            f"Home Assistant refused the service call: {message}",
            suggestions=build_service_suggestions(domain, service, entity_id),
            context=context,
        )
        return response

    def _raise_core_action_error(
        self,
        result: dict[str, Any],
        *,
        domain: str,
        service: str,
        entity_id: str | None,
        target: dict[str, Any] | None,
    ) -> NoReturn:
        raise_tool_error(
            self._core_action_error_response(
                result,
                domain=domain,
                service=service,
                entity_id=entity_id,
                target=target,
            )
        )

    def _build_call_action_response(
        self,
        component_result: dict[str, Any],
        *,
        resolved: ResolvedTarget,
        entity_id: str | None,
        domain: str,
        service: str,
        data: str | dict[str, Any] | None,
        return_response: bool,
        warnings: list[str],
    ) -> dict[str, Any]:
        """Map Core's call_action answer and context into ha_call_service's shape."""
        answer = component_result.get("answer") or {}
        context_id = component_result.get("context_id")
        response: dict[str, Any] = {
            "success": True,
            "domain": domain,
            "service": service,
            "entity_id": self._display_entity_id(resolved, entity_id),
            "parameters": data,
            "message": f"Successfully executed {domain}.{service}",
        }
        if resolved.target is not None:
            response["target"] = resolved.target
        if context_id:
            response["context_id"] = context_id
            response["context"] = {"id": context_id}
        call_warnings = list(warnings)
        if return_response:
            if "response" in answer:
                response["service_response"] = answer["response"]
            else:
                response["service_response"] = None
                call_warnings.append(
                    "return_response=True was requested, but Home Assistant "
                    "returned no response data."
                )
        if call_warnings:
            response.setdefault("warnings", []).extend(call_warnings)
        return response

    async def _call_action_single(
        self,
        *,
        domain: str,
        service: str,
        entity_id: str | None,
        target: dict[str, Any] | None,
        data: str | dict[str, Any] | None,
        resolved: ResolvedTarget,
        return_response: bool,
        wait: bool,
        warnings: list[str],
    ) -> dict[str, Any] | None:
        """Dispatch one call through the component and confirm a single target."""
        primary = (
            resolved.effective[0]
            if len(resolved.effective) == 1
            and is_single_entity_target(resolved.effective[0])
            else None
        )
        should_wait = bool(
            wait
            and primary is not None
            and service in _STATE_CHANGING_SERVICES
            and domain not in _NON_STATE_CHANGING_DOMAINS
        )
        initial_state: str | None = None
        if should_wait and primary is not None:
            initial_state = await self._validate_entity_before_wait(primary)
        result = await self._call_action_via_component(
            action=f"{domain}.{service}",
            target=resolved.target,
            data=resolved.data or None,
            legacy_allowed=target is None,
            without="the target option",
        )
        if result is None:
            return None
        display_id = self._display_entity_id(resolved, entity_id)
        if isinstance(result, _AmbiguousDispatch):
            response = self._build_timeout_response(
                domain, service, display_id, data, return_response=return_response
            )
            response["outcome"] = "unknown"
            if resolved.target is not None:
                response["target"] = resolved.target
            response.setdefault("warnings", []).append(
                "The service call outcome is unknown; check the entity state "
                "before retrying."
            )
            return merge_visibility_warnings(response, warnings)
        if not result["ok"]:
            self._raise_core_action_error(
                result,
                domain=domain,
                service=service,
                entity_id=display_id,
                target=resolved.target,
            )
        response = self._build_call_action_response(
            result,
            resolved=resolved,
            entity_id=entity_id,
            domain=domain,
            service=service,
            data=data,
            return_response=return_response,
            warnings=warnings,
        )
        if should_wait and primary is not None:
            await self._verify_state_change(primary, service, initial_state, response)
        return response

    async def _prepare_component_target(
        self,
        *,
        target: dict[str, Any] | None,
        entity_id: str | None,
        data: str | dict[str, Any] | None,
    ) -> tuple[ResolvedTarget, list[str]]:
        """Resolve, visibility-filter and existence-check a component target."""
        service_data = self._parse_service_data(data, entity_id)
        resolved = await resolve_target(
            self._client,
            target=target,
            entity_id=entity_id,
            data=service_data,
        )
        hidden = await load_service_target_hidden(self._client)
        resolved, hidden_count = filter_hidden_entities(resolved, hidden)
        if hidden_count and not resolved.effective:
            raise_tool_error(
                create_validation_error(
                    "target matches no visible entities; nothing was dispatched.",
                    parameter="target",
                )
            )
        resolved = await verify_explicit_entities(self._client, resolved)
        warnings = list(resolved.warnings)
        if hidden_count:
            warnings.append(
                f"The visibility filter hid {hidden_count} target "
                f"entit{'y' if hidden_count == 1 else 'ies'}; "
                "they were not called."
            )
        return resolved, warnings

    async def _call_service_through_component(
        self,
        *,
        domain: str,
        service: str,
        entity_id: str | None,
        target: dict[str, Any] | None,
        data: str | dict[str, Any] | None,
        return_response: bool,
        wait: bool,
        verbose: bool,
        fields: list[str] | None,
        attribute_keys: list[str] | None,
    ) -> dict[str, Any]:
        """Dispatch a single call through call_action, falling back to REST when it cannot."""
        resolved, warnings = await self._prepare_component_target(
            target=target, entity_id=entity_id, data=data
        )
        response = await self._call_action_single(
            domain=domain,
            service=service,
            entity_id=entity_id,
            target=target,
            data=data,
            resolved=resolved,
            return_response=return_response,
            wait=wait,
            warnings=warnings,
        )
        if response is not None:
            return response
        service_data = self._parse_service_data(data, entity_id)
        should_wait = bool(
            wait
            and entity_id is not None
            and is_single_entity_target(entity_id)
            and service in _STATE_CHANGING_SERVICES
            and domain not in _NON_STATE_CHANGING_DOMAINS
        )
        return await self._call_service_over_rest(
            domain=domain,
            service=service,
            service_data=service_data,
            entity_id=entity_id,
            data=data,
            should_wait=should_wait,
            return_response=return_response,
            verbose=verbose,
            fields=fields,
            attribute_keys=attribute_keys,
            warnings=warnings,
        )

    async def _filter_legacy_visibility(
        self, entity_id: str | None, service_data: dict[str, Any]
    ) -> tuple[str | None, list[str]]:
        """Filter hidden targets on the frozen no-component route in enforce mode."""
        hidden = await load_service_target_hidden(
            self._client, legacy_no_component=True
        )
        warnings: list[str] = []
        if not hidden:
            return entity_id, warnings
        if entity_id:
            requested = entity_id_values(entity_id)
            visible = [item for item in requested if item not in hidden]
            if requested and not visible:
                raise_tool_error(
                    create_validation_error(
                        "target matches no visible entities; nothing was dispatched.",
                        parameter="entity_id",
                    )
                )
            if len(visible) != len(requested):
                entity_id = ",".join(visible)
                service_data["entity_id"] = entity_id
                warnings.append(
                    f"The visibility filter hid {len(requested) - len(visible)} "
                    f"target entit{'y' if len(requested) - len(visible) == 1 else 'ies'}; "
                    "they were not called."
                )
        selection = target_selection_from_args({"data": service_data})
        if any(member in selection for member in TARGET_SCOPE_MEMBERS):
            legacy_resolved = await resolve_target(
                self._client, target=None, entity_id=None, data=service_data
            )
            if hidden.intersection(legacy_resolved.effective):
                raise_tool_error(
                    create_validation_error(
                        "target matches entities hidden by the visibility filter; "
                        "nothing was dispatched.",
                        parameter="data",
                    )
                )
        return entity_id, warnings

    async def _call_service_legacy(
        self,
        *,
        domain: str,
        service: str,
        entity_id: str | None,
        data: str | dict[str, Any] | None,
        return_response: bool,
        wait: bool,
        verbose: bool,
        fields: list[str] | None,
        attribute_keys: list[str] | None,
    ) -> dict[str, Any]:
        """Dispatch a plain call over the frozen no-component REST route."""
        service_data = self._parse_service_data(data, entity_id)
        entity_id, warnings = await self._filter_legacy_visibility(
            entity_id, service_data
        )
        should_wait = bool(
            wait
            and entity_id is not None
            and is_single_entity_target(entity_id)
            and service in _STATE_CHANGING_SERVICES
            and domain not in _NON_STATE_CHANGING_DOMAINS
        )
        return await self._call_service_over_rest(
            domain=domain,
            service=service,
            service_data=service_data,
            entity_id=entity_id,
            data=data,
            should_wait=should_wait,
            return_response=return_response,
            verbose=verbose,
            fields=fields,
            attribute_keys=attribute_keys,
            warnings=warnings,
        )

    async def _dispatch_operation_row(
        self,
        index: int,
        row: BulkControlOperation,
        resolved: ResolvedTarget,
        warnings: list[str],
    ) -> dict[str, Any]:
        """Dispatch one operations row through the component call_action frame."""
        domain, service = row["domain"], row["service"]
        display_id = self._display_entity_id(resolved, row.get("entity_id"))
        result = await self._call_action_via_component(
            action=f"{domain}.{service}",
            target=resolved.target,
            data=resolved.data or None,
            legacy_allowed=False,
            without="the operations batch",
        )
        if result is None:
            raise_component_unusable(None, "the operations batch")
        if isinstance(result, _AmbiguousDispatch):
            row_result: dict[str, Any] = {
                "index": index,
                "domain": domain,
                "service": service,
                "entity_id": display_id,
                "command_sent": True,
                "success": False,
                "partial": True,
                "outcome": "unknown",
                "error": {
                    "code": ErrorCode.TIMEOUT_OPERATION.value,
                    "message": "The service call outcome is unknown; do not "
                    "retry automatically.",
                },
                "warnings": [
                    *warnings,
                    "The service call outcome is unknown; check the entity "
                    "state before retrying.",
                ],
            }
            if resolved.target is not None:
                row_result["target"] = resolved.target
            return row_result
        if not result["ok"]:
            raise_tool_error(
                self._core_action_error_response(
                    result,
                    domain=domain,
                    service=service,
                    entity_id=display_id,
                    target=resolved.target,
                )
            )
        answer = result["answer"]
        context_id = result["context_id"]
        row_result = {
            "index": index,
            "domain": domain,
            "service": service,
            "entity_id": display_id,
            "command_sent": True,
            "success": True,
            "core_answer": answer,
        }
        if resolved.target is not None:
            row_result["target"] = resolved.target
        if context_id:
            row_result["context_id"] = context_id
            row_result["context"] = {"id": context_id}
        if "response" in answer:
            row_result["service_response"] = answer["response"]
        if warnings:
            row_result["warnings"] = list(warnings)
        return row_result

    async def _call_operations_batch(
        self,
        operations: Any,
        *,
        parallel: bool,
        ctx: Context | None,
        domain: str | None,
        service: str | None,
        entity_id: str | None,
        target: dict[str, Any] | None,
        data: dict[str, Any] | None,
        ws_command: str | None,
        return_response: bool,
        verbose: bool,
        result_fields: Any,
        result_attribute_keys: Any,
        wait: bool = True,
    ) -> dict[str, Any]:
        """Run one ``operations`` batch through the component call_action route.

        Each row resolves and validates its target with Core's extraction and
        visibility filtering before anything dispatches; rows go through one
        ``ha_mcp_tools/call_action`` frame each. The component is required: the
        batch never falls back to the legacy per-entity route.
        """
        reject_service_params_beside_operations(
            domain=domain,
            service=service,
            entity_id=entity_id,
            target=target,
            data=data,
            ws_command=ws_command,
            return_response=return_response,
            verbose=verbose,
            result_fields=result_fields,
            result_attribute_keys=result_attribute_keys,
            wait=wait,
        )
        caps = await get_component_caps(self._client)
        if not component_supports(caps, "call_action"):
            raise_component_unusable(caps, "the operations batch")
        return await dispatch_operations(
            self._client,
            operations,
            parallel=parallel,
            ctx=ctx,
            validate_service=self._validate_service_call_params,
            dispatch_row=self._dispatch_operation_row,
            hidden_loader=lambda: load_service_target_hidden(self._client),
        )

    async def _call_service_over_rest(
        self,
        *,
        domain: str,
        service: str,
        service_data: dict[str, Any],
        entity_id: str | None,
        data: str | dict[str, Any] | None,
        should_wait: bool,
        return_response: bool,
        verbose: bool,
        fields: list[str] | None,
        attribute_keys: list[str] | None,
        warnings: list[str],
    ) -> dict[str, Any]:
        """Dispatch one service call over REST and confirm the state change.

        The legacy path: the component is absent, or it never dispatched the
        call. Split out of the tool method to keep its McCabe complexity under
        the repo's C901 threshold (docs/agents/development.md -- no per-file
        exemptions).
        """
        # Capture the initial state before the call for the WS-subscribe
        # verification. A settled 404 (single-entity target definitely does not
        # exist) raises here, BEFORE the dispatch below, so a known-invalid call
        # never reaches the service POST or the 10s confirmation wait. An
        # "unavailable" target is NOT fast-failed here -- dispatching is exactly
        # what might reconnect it; see _verify_state_change for its post-dispatch
        # classification instead.
        initial_state: str | None = None
        if should_wait and entity_id is not None:
            initial_state = await self._validate_entity_before_wait(entity_id)

        try:
            result = await self._client.call_service(
                domain, service, service_data, return_response=return_response
            )
        except HomeAssistantConnectionError as error:
            return self._handle_connection_error(
                error,
                domain=domain,
                service=service,
                entity_id=entity_id,
                data=data,
                return_response=return_response,
                warnings=warnings,
            )

        # Peel the return_response envelope apart BEFORE projection so the
        # response data is emitted once, top-level, and only the changed states
        # reach ``result`` (issue #2085).
        result, service_response, has_response_envelope, envelope_warnings = (
            split_return_response_envelope(result, return_response=return_response)
        )

        projected_result, projection_warnings = self._project_service_result(
            result,
            entity_id=entity_id,
            verbose=verbose,
            fields=fields,
            attribute_keys=attribute_keys,
        )

        response: dict[str, Any] = {
            "success": True,
            "domain": domain,
            "service": service,
            "entity_id": entity_id,
            "parameters": data,
            "result": projected_result,
            "message": f"Successfully executed {domain}.{service}",
        }
        call_warnings = [*projection_warnings, *envelope_warnings, *warnings]
        if call_warnings:
            response.setdefault("warnings", []).extend(call_warnings)

        if has_response_envelope:
            response["service_response"] = service_response

        # Wait for entity state to change
        if should_wait and entity_id is not None:
            await self._verify_state_change(entity_id, service, initial_state, response)

        return response

    @tool(
        name="ha_call_service",
        tags={"Service & Device Control"},
        annotations=write_hints(
            "Call Service", destructive=True, idempotent=False, open_world=False
        ),
    )
    @log_tool_usage
    async def ha_call_service(
        self,
        domain: Annotated[
            str | None,
            Field(
                description=(
                    "Service domain (e.g. 'light', 'climate', 'automation'). Required for a"
                    " service call."
                ),
            ),
        ] = None,
        service: Annotated[
            str | None,
            Field(
                description=(
                    "Service name within domain (e.g. 'turn_on', 'set_temperature', "
                    "'trigger'). Required for a service call."
                ),
            ),
        ] = None,
        entity_id: Annotated[
            str | None,
            Field(
                description=(
                    "Entity ID(s) the service call targets — one ID ('light.living_room') "
                    "or several comma-separated ('light.a,light.b'). Optional for services "
                    "that don't target a specific entity. Wins over target.entity_id "
                    "and over an entity_id inside data; a different target.entity_id "
                    "it replaces is named in a warning."
                ),
            ),
        ] = None,
        target: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Home Assistant target block: entity_id, device_id, area_id, "
                    "floor_id, label_id, and exclude. Core validates and expands "
                    "it, so a scope target reaches every match. A target that "
                    "matches nothing is refused, and IDs Core did not find come "
                    "back under warnings. A target that resolves to several "
                    "entities is not state-confirmed. Requires the ha_mcp_tools "
                    "component."
                ),
            ),
        ] = None,
        data: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Extra service-call parameters beyond entity_id (e.g. "
                    "{'temperature': 22} for climate.set_temperature). Also carries "
                    "the raw command payload when ws_command is set, without "
                    "'type', 'id' and keys starting with '_'. If entity_id "
                    "is also present in data, the entity_id parameter wins."
                ),
            ),
        ] = None,
        return_response: Annotated[
            bool,
            Field(
                description=(
                    "If True, the service's response data is returned once, as the "
                    "top-level 'service_response' key — never nested inside 'result'. "
                    "With the ha_mcp_tools component, a response Home Assistant "
                    "rejects after the service ran still succeeds, with "
                    "'response_error' and a warning not to call it again."
                ),
            ),
        ] = False,
        wait: Annotated[
            bool,
            Field(
                description=(
                    "If True (default), wait for the entity state to change "
                    "before returning. Applies only to state-changing services "
                    "with exactly one effective entity. Multi-entity targets, "
                    "composite entity_id values and scope targets that resolve "
                    "to several entities are not waited on."
                ),
            ),
        ] = True,
        verbose: Annotated[
            bool,
            Field(
                description=(
                    "Legacy no-component route only: return Home Assistant's "
                    "changed-state records unchanged. Component-backed calls "
                    "return Core's answer and context; no changed-state list is "
                    "produced."
                ),
            ),
        ] = False,
        result_fields: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Legacy no-component route only: project each record in "
                    "'result' to these top-level keys (e.g. ['entity_id', 'state']). "
                    "Component-backed calls return no changed-state list."
                ),
            ),
        ] = None,
        result_attribute_keys: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Legacy no-component route only: project each record's "
                    "'attributes' dict to these keys (e.g. ['brightness', "
                    "'rgb_color']). Component-backed calls return no changed-state "
                    "list."
                ),
            ),
        ] = None,
        ws_command: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Advanced escape hatch: send a raw Home Assistant "
                    "WebSocket command that is NOT a registered service and that "
                    "no dedicated tool covers. When set, "
                    "omit domain/service and the other service params. "
                    "ha_list_services(catalog='ws_commands') lists the commands, "
                    "and which ones are refused here and why. Events "
                    "sent before the answer come back under events; a subscription "
                    "is closed after the answer, with a warning, except that "
                    "render_template returns its rendered result."
                ),
            ),
        ] = None,
        operations: Annotated[
            list[SkipValidation[BulkControlOperation]] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Batch mode: several service calls in one call, one row "
                    "per service, e.g. {'domain': 'light', 'service': "
                    "'turn_off', 'entity_id': 'light.kitchen'}. Each row takes "
                    "domain, service and optional entity_id, target or data. A "
                    "row that fails validation is reported in skipped_details "
                    "and the rest still run; a batch in which every row fails "
                    "dispatches nothing. A batch that targets a group together "
                    "with one of its own members is refused. Cannot be combined "
                    "with domain, service, entity_id, target, data or "
                    "ws_command. Requires the ha_mcp_tools component."
                )
            ),
        ] = None,
        parallel: Annotated[
            bool,
            Field(
                description=(
                    "Batch mode only: dispatch the rows concurrently (default) "
                    "or one at a time."
                ),
            ),
        ] = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Call a Home Assistant service, run an operations batch, or send a WebSocket command.

        When NOT to use: a dedicated tool that covers the job. It validates the
        request, reports the outcome in its own terms, and stays available where
        a security policy gates this tool. For example: turn an automation on or
        off or run it now with ha_config_set_automation (enabled / run_actions);
        start or stop a script, or run actions, with ha_config_set_script (run /
        run_sequence); activate a scene with ha_config_set_scene (activate);
        manage apps (add-ons) with ha_manage_app; handle updates and Repairs
        issues with ha_manage_updates; set an integration's log level with
        ha_set_integration (log_level).

        Services follow the pattern domain.service (e.g., light.turn_on,
        climate.set_temperature); ha_list_services lists them with their fields.
        Component-backed calls run Core's own call_action tool, so the service's
        target validation, expansion and answer are Core's. The response carries
        ``context_id`` and ``context.id`` (the event context Core used); a call
        that asks for ``return_response`` surfaces Core's answer under
        ``service_response``.

        EXAMPLES:
        - ha_call_service("light", "turn_on", entity_id="light.living_room")
        - ha_call_service("climate", "set_temperature", entity_id="climate.thermostat", data={"temperature": 22})
        - ha_call_service("light", "turn_on", target={"area_id": "kitchen"})
        - ha_call_service("cover", "set_cover_position", target={"area_id": "hall", "exclude": {"entity_id": "cover.door"}}, data={"position": 40})
        - ha_call_service(operations=[{"domain": "light", "service": "turn_off", "entity_id": "light.kitchen"}, {"domain": "switch", "service": "turn_on", "target": {"area_id": "office"}}])

        For detailed service documentation, use ha_get_skill_guide.

        **WebSocket command escape hatch (advanced):**
        Some Home Assistant operations are WebSocket-only commands, not
        registered services. Pass ``ws_command`` (instead of domain/service) to
        send one no dedicated tool covers, with its parameters in ``data``:
        ha_call_service(ws_command="<command type>", data={...}).

        Unavailable in Read Only Mode, including read-like services and WebSocket
        commands. Use dedicated read tools while that mode is enabled.
        """
        # Guard the escape hatch itself as well as the MCP catalog/middleware:
        # direct dispatch must never reach either transport in read-only mode.
        require_write_access("ha_call_service")

        # Batch mode: several entity actions in one call. The rows carry their own
        # service call fields, so a single-call parameter beside them has no
        # meaning and is refused rather than silently ignored.
        if operations is not None:
            return await self._call_operations_batch(
                operations,
                parallel=parallel,
                ctx=ctx,
                domain=domain,
                service=service,
                entity_id=entity_id,
                target=target,
                data=data,
                ws_command=ws_command,
                return_response=return_response,
                verbose=verbose,
                result_fields=result_fields,
                result_attribute_keys=result_attribute_keys,
                wait=wait,
            )
        if parallel is False:
            raise_tool_error(
                create_validation_error(
                    "'parallel' is a batch-mode parameter and cannot be used with "
                    "a single service call. Send either one service call without "
                    "'parallel', or an operations batch.",
                    parameter="parallel",
                )
            )

        # WebSocket-command escape hatch (issue #1839): reach WS commands that
        # aren't registered services.
        if ws_command is not None:
            self._reject_incompatible_ws_params(
                entity_id,
                target,
                return_response,
                verbose,
                result_fields,
                result_attribute_keys,
            )
            return await self._call_ws_command(
                ws_command, data, domain=domain, service=service
            )

        domain, service = self._validate_service_call_params(domain, service)
        try:
            parsed_result_fields, parsed_result_attribute_keys = (
                self._parse_result_projection_params(
                    result_fields, result_attribute_keys
                )
            )
            caps = await get_component_caps(self._client)
            use_component = component_supports(caps, "call_action")
            if target is not None and not use_component:
                raise_component_unusable(caps, "the target option")
            if use_component:
                return await self._call_service_through_component(
                    domain=domain,
                    service=service,
                    entity_id=entity_id,
                    target=target,
                    data=data,
                    return_response=return_response,
                    wait=wait,
                    verbose=verbose,
                    fields=parsed_result_fields,
                    attribute_keys=parsed_result_attribute_keys,
                )
            return await self._call_service_legacy(
                domain=domain,
                service=service,
                entity_id=entity_id,
                data=data,
                return_response=return_response,
                wait=wait,
                verbose=verbose,
                fields=parsed_result_fields,
                attribute_keys=parsed_result_attribute_keys,
            )
        except HomeAssistantConnectionError as error:
            return self._handle_connection_error(
                error,
                domain=domain,
                service=service,
                entity_id=entity_id,
                data=data,
                return_response=return_response,
            )
        except ToolError:
            raise
        except Exception as error:  # noqa: BLE001
            self._raise_unexpected_call_service_error(
                error,
                domain=domain,
                service=service,
                entity_id=entity_id,
                hint=await response_call_failed_hint(self._client, return_response),
            )
            return (
                None  # unreachable: _raise_unexpected_call_service_error always raises
            )

    @tool(
        name="ha_get_operation_status",
        tags={"Service & Device Control"},
        annotations=read_only_hints("Get Operation Status", open_world=False),
    )
    @log_tool_usage
    async def ha_get_operation_status(
        self,
        operation_id: Annotated[
            str | list[str],
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Single operation ID, or a list of IDs for a bulk status check."
                ),
            ),
        ],
        timeout_seconds: Annotated[
            float,
            Field(
                ge=0,
                allow_inf_nan=False,
                description=(
                    "Seconds to wait for a pending operation to finish before "
                    "returning its status. 0 returns the current status at once."
                ),
            ),
            # Home Assistant's MCP client abandons any call after 10 seconds.
        ] = 8,
    ) -> dict[str, Any]:
        """
        Get the status of one or more device operations with real-time WebSocket verification.

        Bulk checks poll all operations concurrently under one shared
        timeout_seconds window and report per-item failures inside
        detailed_results instead of aborting the batch.

        Use this to track the operation_ids that ha_call_service's batch returns.
        For current entity states, use ha_get_state instead.
        """
        try:
            # JSON_STRING_COERCION turns a '["op1","op2"]' string into a list
            # before the body runs, so operation_id is already the final shape.
            if isinstance(operation_id, list):
                result = await self._device_tools.get_bulk_operation_status(
                    operation_ids=operation_id, timeout_seconds=timeout_seconds
                )
                return cast(dict[str, Any], result)
            result = await self._device_tools.get_device_operation_status(
                operation_id=operation_id, timeout_seconds=timeout_seconds
            )
            return cast(dict[str, Any], result)
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            op_context: dict[str, Any] = {"operation_id": operation_id}
            exception_to_structured_error(
                e,
                context=op_context,
                suggestions=[
                    "Verify the operation ID(s) are valid",
                    "Use ha_get_state() to check current entity states instead",
                ],
            )
            return None  # unreachable: exception_to_structured_error always raises


def register_service_tools(
    mcp: Any, client: HomeAssistantClient, **kwargs: Any
) -> None:
    """Register service call and operation monitoring tools with the MCP server."""
    device_tools = kwargs.get("device_tools")
    if not device_tools:
        raise ValueError("device_tools is required for service tools registration")
    register_tool_methods(mcp, ServiceTools(client, device_tools))
