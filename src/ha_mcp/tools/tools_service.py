"""``ha_call_service`` and ``ha_call_event``.

A service call goes through the component (``service_calls.py``). The REST
route here serves only installations without it and is frozen.
"""

import logging
from collections.abc import Callable
from typing import Annotated, Any, NoReturn

import httpx
from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantClient,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..client.service_identifiers import service_identifier_errors
from ..errors import (
    ErrorCode,
    create_entity_not_found_error,
    create_entity_unavailable_after_dispatch_error,
    create_error_response,
    create_validation_error,
)
from ..read_only import WS_READS, require_write_access
from .backup_access import guard_snapshot_route
from .coercion import JSON_STRING_COERCION, parse_string_list_param
from .component_advice import raise_component_unusable
from .component_api import get_component_caps
from .config_entry_flow import is_component_domain
from .event_call import EventCallMixin
from .helpers import (
    _parse_json_dict_param,
    exception_to_structured_error,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
)
from .integration_ws_commands import (
    raise_unanswered,
    refuse_gated_service,
    refuse_ws_command,
    released_command_warnings,
)
from .no_component import no_component_only
from .response_helpers import compact_service_result, project_entity_record
from .service_calls import ServiceCall, send_service_call, service_call_reply
from .service_response import (
    COMPONENT_RESPONSE_UNCONFIRMED_WARNING,
    response_call_failed_hint,
    split_return_response_envelope,
)
from .tool_hints import write_hints
from .util_helpers import (
    _SERVICE_TO_STATE,
    is_single_entity_target,
)
from .ws_waiters import wait_for_state_change

logger = logging.getLogger(__name__)

#: Changed states and the entities a call targets -> the reply's records and
#: warnings.
type _Projection = Callable[
    [list[dict[str, Any]], str | None], tuple[list[dict[str, Any]], list[str]]
]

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

# More of them, confirmed through the component only: it takes any state the
# target reports as the answer, where the route without it needs one to expect.
_COMPONENT_CONFIRMED_SERVICES = _STATE_CHANGING_SERVICES | {
    "open_cover",
    "close_cover",
    "open_valve",
    "close_valve",
    "alarm_arm_home",
    "alarm_arm_away",
    "alarm_arm_night",
    "alarm_disarm",
    "volume_set",
    "media_next_track",
    "media_previous_track",
    "set_humidity",
    "start",
    "return_to_base",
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


def _build_service_suggestions(
    domain: str, service: str, entity_id: str | None
) -> list[str]:
    """Build common error suggestions for service call failures."""
    return [
        f"Verify {entity_id} exists using ha_get_state()"
        if entity_id
        else "Specify an entity_id for targeted service calls",
        f"Check available services for {domain} domain using ha_get_skill_guide",
        "Use ha_search() to find correct entity IDs",
    ]


class ServiceTools(EventCallMixin):
    """The service call and event tools."""

    def __init__(self, client: HomeAssistantClient) -> None:
        self._client = client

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
        given: dict[str, Any],
    ) -> None:
        """Refuse service-call parameters beside ``ws_command``: silently
        ignoring them would be a confusing no-op."""
        if offenders := [name for name, value in given.items() if value]:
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
        with a warning that says so.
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
          ``split_return_response_envelope`` — and the component sends the
          response apart from the states.)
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
    ) -> dict[str, Any]:
        """Handle a HomeAssistantConnectionError raised while calling a service.

        Timeouts are treated as partial success (the service was dispatched but
        Home Assistant did not respond in time) and return a partial-success
        response. Non-timeout connection errors raise a structured ToolError.
        """
        # Check if this is a timeout - for service calls, timeouts typically
        # mean the service was dispatched but HA didn't respond in time.
        # The operation is likely still running (e.g., update.install, long automations).
        if isinstance(error.__cause__, httpx.TimeoutException):
            return self._build_timeout_response(
                domain, service, entity_id, data, return_response=return_response
            )
        # Non-timeout connection errors are real failures
        exception_to_structured_error(
            error,
            context={
                "domain": domain,
                "service": service,
                "entity_id": entity_id,
            },
            suggestions=_build_service_suggestions(domain, service, entity_id),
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
        suggestions = _build_service_suggestions(domain, service, entity_id)
        if hint:
            suggestions.insert(0, hint)
        if entity_id:
            suggestions.append(
                f"For universal control: ha_call_service('homeassistant', 'toggle', entity_id='{entity_id}')"
            )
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

    @classmethod
    def _service_call(
        cls, wait: bool, domain: str | None, service: str | None, **fields: Any
    ) -> ServiceCall:
        """One call past the tool's guards, with when and on what to confirm it."""
        domain, service = cls._validate_service_call_params(domain, service)
        return ServiceCall(
            domain,
            service,
            **fields,
            confirm=wait
            and service in _COMPONENT_CONFIRMED_SERVICES
            and (
                domain == "homeassistant" or domain not in _NON_STATE_CHANGING_DOMAINS
            ),
            expected_state=_SERVICE_TO_STATE.get(service),
        )

    def _unanswered(
        self, call: ServiceCall, error: HomeAssistantConnectionError
    ) -> dict[str, Any]:
        """A partial reply for a call sent without an answer in time; raises when
        it was not sent or the connection was lost."""
        if isinstance(error, HomeAssistantCommandNotSent):
            exception_to_structured_error(error, context=call.named())
        if not error.timed_out:
            raise_unanswered(
                call.action,
                error,
                read=False,
                context=call.named(),
                hint="Read the targets with ha_get_state",
            )
        # Any action may have had a response, which came back with the answer.
        reply = self._build_timeout_response(
            call.domain, call.service, call.entity_id, call.data, return_response=True
        )
        return {**reply, **call.named()}

    @no_component_only
    async def _call_service_over_rest(
        self,
        call: ServiceCall,
        *,
        return_response: bool,
        project: _Projection,
    ) -> dict[str, Any]:
        """Core's REST service call, for an installation without the component."""
        domain, service, entity_id = call.domain, call.service, call.entity_id
        should_wait = (
            call.confirm
            and entity_id is not None
            and service in _STATE_CHANGING_SERVICES
            and domain not in _NON_STATE_CHANGING_DOMAINS
        )
        try:
            # A settled 404 raises here, before the dispatch. An "unavailable"
            # target does not: the call may be what reconnects it.
            initial_state = (
                await self._validate_entity_before_wait(entity_id)
                if should_wait
                else None
            )
            result = await self._client.call_service(
                domain,
                service,
                self._parse_service_data(call.data, entity_id),
                return_response=return_response,
            )
            result, service_response, has_response_envelope, warnings = (
                split_return_response_envelope(result, return_response=return_response)
            )
            projected, projection_warnings = project(result, entity_id)
            response: dict[str, Any] = {
                "success": True,
                **call.named(),
                "parameters": call.data,
                "result": projected,
            }
            if warnings := [*projection_warnings, *warnings]:
                response["warnings"] = warnings
            if has_response_envelope:
                response["service_response"] = service_response
            if should_wait and entity_id is not None:
                await self._verify_state_change(
                    entity_id, service, initial_state, response
                )
            return response
        except HomeAssistantConnectionError as error:
            return self._handle_connection_error(
                error,
                domain=domain,
                service=service,
                entity_id=entity_id,
                data=call.data,
                return_response=return_response,
            )
        except ToolError:
            raise
        except Exception as error:
            self._raise_unexpected_call_service_error(
                error,
                domain=domain,
                service=service,
                entity_id=entity_id,
                hint=await response_call_failed_hint(self._client, return_response),
            )
            raise  # unreachable: _raise_unexpected_call_service_error always raises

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
                    "Service domain, e.g. 'light', 'climate' or 'automation'. Required "
                    "for a service call."
                ),
            ),
        ] = None,
        service: Annotated[
            str | None,
            Field(
                description=(
                    "Service name within the domain, e.g. 'turn_on' or "
                    "'set_temperature'. Required for a service call."
                ),
            ),
        ] = None,
        entity_id: Annotated[
            str | None,
            Field(
                description=(
                    "Entity ID(s) the call targets: one, or several comma-separated "
                    "('light.a,light.b'). Short for target.entity_id."
                ),
            ),
        ] = None,
        data: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "The service's own fields, e.g. {'temperature': 22}. With the "
                    "ha_mcp_tools component, templates in it are rendered, as in a "
                    "script action. With ws_command, the "
                    "command's own fields, without 'type', 'id' and keys starting "
                    "with '_'."
                ),
            ),
        ] = None,
        target: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Home Assistant's target block as in a script action, e.g. "
                    "{'area_id': 'kitchen', 'exclude': {'entity_id': 'light.sink'}}. "
                    "Needs the ha_mcp_tools component. "
                    "ws_command='extract_from_target' with data={'target': {...}} "
                    "lists what a target reaches without acting."
                ),
            ),
        ] = None,
        return_response: Annotated[
            bool,
            Field(
                description=(
                    "Only without the ha_mcp_tools component: ask for the service's "
                    "response data. With the component it always comes back, as "
                    "service_response."
                ),
            ),
        ] = False,
        wait: Annotated[
            bool,
            Field(
                description=(
                    "Wait up to 10 seconds for the targeted entities to report the "
                    "change (default). Applies to the common on/off, open/close, "
                    "lock, set and media services; with the ha_mcp_tools component, "
                    "entities that did not report are listed in unconfirmed."
                ),
            ),
        ] = True,
        verbose: Annotated[
            bool,
            Field(
                description=(
                    "Return every changed state in 'result' in full. Large for nested "
                    "groups; prefer result_fields / result_attribute_keys."
                ),
            ),
        ] = False,
        result_fields: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Keep only these top-level keys of each state in 'result' (e.g. "
                    "['entity_id', 'state']), in place of the default compaction."
                ),
            ),
        ] = None,
        result_attribute_keys: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Keep only these keys of each state's 'attributes' (e.g. "
                    "['brightness', 'rgb_color']), in place of the default compaction."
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
    ) -> dict[str, Any]:
        """Call any Home Assistant service or WebSocket command: the catch-all escape hatch.

        When NOT to use: a dedicated tool that covers the job. It validates the
        request, reports the outcome in its own terms, and stays available where
        a security policy gates this tool. For example: turn an automation on or
        off or run it now with ha_config_set_automation (enabled / run_actions);
        start or stop a script, or run actions, with ha_config_set_script (run /
        run_sequence); activate a scene with ha_config_set_scene (activate);
        manage apps (add-ons) with ha_manage_app; handle updates and Repairs
        issues with ha_manage_updates; set an integration's log level with
        ha_set_integration (log_level).

        When to use: a service no dedicated tool covers. ha_list_services lists
        the services with their targets and fields. One call acts on many devices
        at once through target. ws_command reaches the operations Home Assistant
        offers only as WebSocket commands.

        EXAMPLES:
        - ha_call_service("light", "turn_on", entity_id="light.living_room")
        - ha_call_service("climate", "set_temperature", entity_id="climate.thermostat", data={"temperature": 22})
        - ha_call_service("light", "turn_off", target={"floor_id": "upstairs", "exclude": {"entity_id": "light.nursery"}})
        - ha_call_service(ws_command="<command type>", data={...})

        ``result`` lists the targeted entities' states after the call, changed
        or not, and without a target the states the call changed. Heavy
        attribute lists are left out.

        Unavailable in Read Only Mode, including read-like services and WebSocket
        commands. Use dedicated read tools while that mode is enabled.
        """
        # Guard the escape hatch itself as well as the MCP catalog/middleware:
        # direct dispatch must never reach either transport in read-only mode.
        require_write_access("ha_call_service")
        if ws_command is not None:
            self._reject_incompatible_ws_params(
                {
                    "entity_id": entity_id,
                    "target": target,
                    "return_response": return_response,
                    "verbose": verbose,
                    "result_fields": result_fields,
                    "result_attribute_keys": result_attribute_keys,
                }
            )
            return await self._call_ws_command(
                ws_command, data, domain=domain, service=service
            )

        fields, attribute_keys = self._parse_result_projection_params(
            result_fields, result_attribute_keys
        )

        def project(
            states: list[dict[str, Any]], targeted: str | None
        ) -> tuple[list[dict[str, Any]], list[str]]:
            return self._project_service_result(
                states,
                entity_id=targeted,
                verbose=verbose,
                fields=fields,
                attribute_keys=attribute_keys,
            )

        call = self._service_call(
            wait, domain, service, entity_id=entity_id, target=target, data=data
        )
        try:
            seen = await send_service_call(
                self._client, call, timeout=CONFIRMATION_TIMEOUT_S
            )
        except HomeAssistantConnectionError as error:
            return self._unanswered(call, error)
        if seen is not None:
            return service_call_reply(
                call, seen, project, return_response=return_response
            )
        if target:
            raise_component_unusable(
                await get_component_caps(self._client),
                "'target' cannot be used, and nothing was sent",
            )
        return await self._call_service_over_rest(
            call, return_response=return_response, project=project
        )


def register_service_tools(
    mcp: Any, client: HomeAssistantClient, **kwargs: Any
) -> None:
    """Register the service call and event tools with the MCP server."""
    register_tool_methods(mcp, ServiceTools(client))
