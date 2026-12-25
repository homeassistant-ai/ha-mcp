"""The errors a flow step call raises, on either route.

Each carries what Home Assistant answered: its refusal, the form it returned
with ``errors``, or the abort that ended the flow. The flow stays open unless
Home Assistant ended it. Also the checks of ha_set_integration's reconfigure
and mode arguments.
"""

from typing import Any, NoReturn

from ..client.rest_client import HomeAssistantAPIError, HomeAssistantAuthError
from ..error_wording import names_flow_tool_argument
from ..errors import ErrorCode, create_error_response
from ..redaction import redact_flow_schema, redaction_enabled
from .component_advice import COMPONENT_INSTALL_HINT
from .flow_target import FlowTarget
from .helpers import APPLIED_BUT_UNVERIFIED, raise_tool_error


def _parse_flow_api_error(api_error: HomeAssistantAPIError) -> dict[str, Any]:
    """Core's REST refusal of a flow call: ``message`` (its ``message`` text,
    its field errors and any ``description_placeholders``, else the client's
    error text), ``field_errors`` (its ``errors`` map) and ``raw`` (the body)."""
    body = api_error.response_data or {}
    field_errors: dict[str, Any] = {}
    message_parts: list[str] = []
    if isinstance(body, dict):
        errors_field = body.get("errors")
        if isinstance(errors_field, dict):
            field_errors = {k: v for k, v in errors_field.items() if isinstance(k, str)}
        msg = body.get("message")
        if isinstance(msg, str) and msg.strip():
            message_parts.append(msg.strip())
        message_parts.extend(f"{key}: {val}" for key, val in field_errors.items())
        placeholders = body.get("description_placeholders")
        if isinstance(placeholders, dict):
            message_parts.extend(
                f"{key}: {val.strip()}"
                for key, val in placeholders.items()
                if isinstance(val, str) and val.strip()
            )
    if not message_parts:
        message_parts.append(str(api_error))
    return {
        "message": " | ".join(dict.fromkeys(message_parts)),
        "field_errors": field_errors,
        "raw": body if isinstance(body, dict) else None,
    }


FLOW_STILL_OPEN = (
    "The flow is still open: answer the step again with the same target and "
    "flow_id, giving the whole answer (nothing from the rejected one is kept), "
    "or add abort=True instead to end it."
)


def redacted_step(step: dict[str, Any]) -> dict[str, Any]:
    """``step`` with its form's stored secrets redacted under redact_secrets:
    the form carries the persisted values as suggested values (#2157)."""
    if not redaction_enabled():
        return step
    return {
        **step,
        **{
            key: redact_flow_schema(step[key])
            for key in ("fields", "data_schema")
            if isinstance(step.get(key), list)
        },
    }


_NO_FLOW_OPEN = (
    "The message is Home Assistant's own reason for refusing the call. No flow "
    "is open, so there is nothing to abort."
)

_FLOW_ENDED = (
    "Home Assistant ended the flow itself, for the reason in the message. No "
    "flow is open, so there is nothing to abort."
)

# Core's flow tools name their own arguments in their refusals.
_CORE_ARGUMENTS = (
    "Home Assistant's next_step_id is this tool's menu_choice, and its "
    "user_input is config."
)


def raise_flow_refusal(
    message: str,
    error: dict[str, Any],
    flow_id: str | None,
    *,
    code: ErrorCode = ErrorCode.SERVICE_CALL_FAILED,
    suggestions: list[str] | None = None,
) -> NoReturn:
    """Core refused the call: its text leads, its error data rides along."""
    raise_tool_error(
        create_error_response(
            code,
            message,
            suggestions=[
                *([_CORE_ARGUMENTS] if names_flow_tool_argument(message) else []),
                FLOW_STILL_OPEN if flow_id else _NO_FLOW_OPEN,
                *(suggestions or []),
            ],
            context={"flow_id": flow_id, "core_error": error},
        )
    )


def auth_caused(err: BaseException) -> bool:
    """Whether ``err`` comes from a refused token: an auth failure, not a
    lost reply, though the client may wrap it in a connection error."""
    cause: BaseException | None = err
    while cause is not None:
        if isinstance(cause, HomeAssistantAuthError):
            return True
        cause = cause.__cause__
    return False


def raise_rejected_answer(flow_id: str, step: dict[str, Any]) -> NoReturn:
    """The form came back with ``errors`` right after it was answered."""
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            "Home Assistant rejected the answer",
            suggestions=[FLOW_STILL_OPEN],
            context={
                "flow_id": flow_id,
                "errors": step.get("errors"),
                "step": redacted_step(step),
            },
        )
    )


def raise_flow_abort(step: dict[str, Any]) -> NoReturn:
    """The flow ended in an abort that failed the call."""
    reason, description = step.get("reason"), step.get("description")
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            f"Home Assistant ended the flow: {description or reason}",
            suggestions=[_FLOW_ENDED],
            context={"reason": reason, "description": description, "step": step},
        )
    )


def raise_not_opened(target: FlowTarget, flow_id: str, *, unreadable: bool) -> NoReturn:
    """A flow_id continues or ends only the flow of the call's target."""
    hint = (
        " Home Assistant does not say what this flow was opened for without "
        f"the ha_mcp_tools component, unless it lists it among the flows no "
        f"user started. {COMPONENT_INSTALL_HINT}"
        if unreadable
        else ""
    )
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Flow {flow_id!r} was not opened as the {target.kind} flow of this "
            "call's target. Nothing was sent to the flow",
            suggestions=["Start the flow again without flow_id." + hint],
            context={"flow_id": flow_id, "flow_kind": target.kind},
        )
    )


def raise_no_answer(
    cause: BaseException, *, flow_id: str | None, submitted: dict[str, Any]
) -> NoReturn:
    """A start or an answer whose reply was lost: it may have been applied."""
    raise_tool_error(
        create_error_response(
            ErrorCode.TIMEOUT_OPERATION
            if isinstance(cause, TimeoutError)
            else ErrorCode.SERVICE_CALL_FAILED,
            "The flow call got no answer from Home Assistant "
            f"({type(cause).__name__}); the change may have been applied",
            suggestions=[
                (
                    "Do not retry automatically: a retry can create a duplicate "
                    "entry or repeat the change. Check Home Assistant first."
                )
            ],
            context={
                "flow_id": flow_id,
                "status": APPLIED_BUT_UNVERIFIED,
                "submitted_keys": sorted(submitted),
                "cause": str(cause),
            },
        )
    )


def reject_reconfigure_conflicts(
    reconfigure: bool, domain: str | None, enabled: bool | None
) -> None:
    """Reconfigure names its entry by entry_id and takes no domain or enabled."""
    if reconfigure and (domain is not None or enabled is not None):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Reconfigure mode requires entry_id; do not "
                "combine it with domain or enabled",
                context={"domain": domain, "enabled": enabled},
            )
        )


def reject_set_integration_mode_conflicts(
    entry_id: str | None,
    domain: str | None,
    enabled: bool | None,
    config: object,
    *,
    flow_args: list[str],
) -> None:
    """Reject ha_set_integration argument combinations that name two modes or none."""
    if domain is not None and entry_id is not None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Pass either 'domain' (add a new integration) or "
                "'entry_id' (modify an existing one), not both",
                context={"entry_id": entry_id, "domain": domain},
            )
        )
    if enabled is not None and (domain is not None or config is not None or flow_args):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "'enabled' is mutually exclusive with 'domain', 'config' and "
                "the flow parameters — enable/disable is a separate call",
                context={"entry_id": entry_id, "domain": domain},
            )
        )
    if domain is None and entry_id is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Name the target: 'domain' to add an integration, or "
                "'entry_id' (its options flow, or with 'enabled' to "
                "enable/disable it). A flow_id goes with the domain or "
                "entry_id its flow was opened for",
                suggestions=[
                    "Use ha_get_integration() to find valid config entry IDs",
                ],
            )
        )
