"""How a tool reports a WebSocket command Core refused.

``run_ws_command`` raises Core's refusal as ``HomeAssistantCommandError``. A
tool either raises it on as its own structured error, with Core's code and
message kept, or says in a warning what Core refused beside a call that
succeeded.
"""

from __future__ import annotations

from typing import Any, NoReturn

from ..client.exceptions import HomeAssistantCommandNotSent
from ..client.rest_client import HomeAssistantCommandError
from ..client_error_responses import core_error_code
from ..errors import ErrorCode, create_error_response
from .helpers import core_error_message, raise_tool_error


def core_refusal_fields(refusal: HomeAssistantCommandError) -> dict[str, Any]:
    """What Core sent with a refused WebSocket command, for an error's
    context: its code as ``ha_error_code`` and, where it sent them, its
    translation key, domain and placeholders, which the frontend localizes
    the message from."""
    fields = refusal.refusal_fields()
    fields.pop("empty_error_message", None)
    return {"ha_error_code": fields.pop("error_code"), **fields}


def refusal_code(
    refusal: HomeAssistantCommandError, entity_id: str | None = None
) -> ErrorCode:
    """The HA-MCP code for a refusal (:func:`core_error_code`); ``entity_id`` is
    the entity the command was about."""
    return core_error_code(
        refusal.code,
        translation_domain=refusal.translation_domain,
        translation_key=refusal.translation_key,
        entity_id=entity_id,
    )


def raise_core_refusal(
    what: str,
    refusal: HomeAssistantCommandError,
    context: dict[str, Any] | None = None,
    suggestions: list[str] | None = None,
    suffix: str = "",
    entity_id: str | None = None,
    code: ErrorCode | None = None,
) -> NoReturn:
    """Raise a refused WebSocket command as ``{what}: <error>{suffix}``, the
    error without the client's prefix, coded by :func:`refusal_code`, with
    Core's own code and translation fields kept (:func:`core_refusal_fields`).

    ``code`` replaces the mapped code: where the command gives Core's code a
    narrower meaning, such as a registry delete's ``invalid_info`` for an id it
    does not hold, or where callers rely on one code.

    ``entity_id`` only for a command whose ``not_found`` means that entity
    (:func:`raise_entity_refusal`): in another command's context it names what
    a missing trace or event belongs to."""
    context = context or {}
    raise_tool_error(
        create_error_response(
            code or refusal_code(refusal, entity_id),
            f"{what}: {core_error_message(refusal)}{suffix}",
            suggestions=suggestions,
            context={**context, **core_refusal_fields(refusal)},
        )
    )


def failure_text(error: Exception) -> str:
    """Why a command failed, for a warning: Core's message and code when it
    refused, else the client's own error."""
    if isinstance(error, HomeAssistantCommandError):
        return f"{core_error_message(error)} (Core code: {error.code or 'none'})"
    return str(error)


def failure_warning(what: str, error: Exception) -> str:
    """The warning for a command that failed beside a call that succeeded."""
    return f"{what}: {failure_text(error)}"


def later_write_warning(saved: str, what: str, error: Exception) -> str:
    """The warning for a write that did not succeed after another was
    ``saved``. One sent without an answer may have been applied."""
    failed = isinstance(error, (HomeAssistantCommandError, HomeAssistantCommandNotSent))
    outcome = "failed" if failed else "got no answer and may have been applied"
    return failure_warning(f"{saved} but {what} {outcome}", error)


def refused_read(what: str, refusal: HomeAssistantCommandError) -> str:
    """The warning for a read Core refused."""
    return failure_warning(f"Could not read {what}", refusal)


def raise_entity_refusal(
    what: str,
    refusal: HomeAssistantCommandError,
    entity_id: str,
    suggestions: list[str] | None = None,
    context: dict[str, Any] | None = None,
) -> NoReturn:
    """:func:`raise_core_refusal` for a command on one entity; when Core does
    not know the entity, the caller is also told how to find a valid id."""
    unknown = refusal_code(refusal, entity_id) is ErrorCode.ENTITY_NOT_FOUND
    raise_core_refusal(
        what,
        refusal,
        {"entity_id": entity_id, **(context or {})},
        ["Use ha_search() to find valid entity IDs"] if unknown else suggestions,
        entity_id=entity_id,
    )
