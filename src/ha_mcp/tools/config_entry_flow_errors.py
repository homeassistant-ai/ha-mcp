"""Error reporting for config-entry flow steps.

Turns Home Assistant's answers to a flow submit (a 400/422 body, a form
with ``errors``, an ``abort`` step) into structured ``ToolError``s, and holds
the reconfigure outcome vocabulary those errors carry, and the checks of
ha_set_integration's reconfigure and mode arguments.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, NoReturn

from ..client.rest_client import HomeAssistantAPIError
from ..errors import ErrorCode, create_error_response
from ..redaction import redact_flow_schema, redaction_enabled
from .component_flow import core_flow_step
from .config_entry_flow_introspect import menu_choices
from .flow_translations import flow_text, strings_in_language, strings_unread_warning
from .helpers import raise_tool_error

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FlowRef:
    """Where a flow's strings live: ``component.<domain>.<path>``.

    ``path`` is ``config`` (config and reconfigure flows), ``options``,
    ``config_subentries.<type>`` or ``issues.<key>.fix_flow`` (a Repairs
    issue's fix flow). An options or subentry flow can name its
    entry's ``entry_id`` and leave ``domain`` ``None``: the error, abort and
    progress texts then read the domain from the entry, while
    ``describe_form`` shows no help text. ``placeholders`` fill a text under
    the step's own ``description_placeholders``, as the frontend fills a fix
    flow's texts with its issue's.
    """

    domain: str | None
    path: str
    entry_id: str | None = None
    placeholders: Mapping[str, Any] | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.path.split(".")[0] not in {
            "config",
            "options",
            "config_subentries",
            "issues",
        }:
            raise ValueError(f"Not a flow path: {self.path!r}")


async def _flow_texts(
    client: Any,
    flow: FlowRef | None,
    step: dict[str, Any],
    kind: str,
    keys: dict[str, Any],
) -> dict[str, Any]:
    """Core's text for each ``<path>.<kind>.<key>``, as the frontend looks it up.

    ``keys`` maps an output key (a field name, or ``reason_text`` /
    ``progress_action_text``) to its translation key; a key Core ships no
    string for is left out, so the caller keeps the raw key. A failed strings
    read, or a failed read of the entry's domain, gives ``warnings`` instead.
    """
    if flow is None or not keys:
        return {}
    domain, path = flow.domain, flow.path
    # A fix flow's texts stay under the issue's domain, as the frontend reads
    # them; elsewhere a translation_domain says the reason belongs to another
    # integration, and a subentry abort reads it under that integration's
    # config strings, as the frontend does.
    if isinstance(step.get("translation_domain"), str) and not path.startswith(
        "issues."
    ):
        domain = step["translation_domain"]
        if kind == "abort" and path.startswith("config_subentries."):
            path = "config"
    elif domain is None and flow.entry_id:
        try:
            domain = (await client.get_config_entry(flow.entry_id)).get("domain")
        except Exception:  # the text is best effort
            logger.warning(
                "domain of %s for flow text failed", flow.entry_id, exc_info=True
            )
            return {
                "warnings": [
                    f"The domain of config entry {flow.entry_id} could not be "
                    "read, so Home Assistant's texts for this flow step are "
                    "missing"
                ]
            }
    if not isinstance(domain, str):
        return {}
    strings, unread = await strings_in_language(client, domain, path.split(".")[0])
    if strings is None:
        return {"warnings": [strings_unread_warning(domain)]}
    placeholders = {
        **(flow.placeholders or {}),
        **(step.get("description_placeholders") or {}),
    }
    texts = {
        name: flow_text(strings, domain, f"{path}.{kind}.{key}", placeholders)
        for name, key in keys.items()
        if isinstance(key, str)
    }
    found: dict[str, Any] = {name: text for name, text in texts.items() if text}
    if unread:
        found["warnings"] = [unread]
    return found


async def _core_step(
    client: Any, flow: FlowRef | None, step: dict[str, Any]
) -> dict[str, Any] | None:
    """Home Assistant's own formatting of ``step`` (2026.12, through the
    component), or ``None``: the texts are then read by ``_flow_texts``."""
    if flow is None:
        return None
    return await core_flow_step(client, flow.path, step, flow.placeholders)


async def error_texts(
    client: Any, flow: FlowRef | None, step: dict[str, Any]
) -> dict[str, Any]:
    """Core's text for each error of a form returned with ``errors``, by
    field, plus ``warnings`` when Core's strings could not be read."""
    errors = step.get("errors")
    if not isinstance(errors, dict) or not errors:
        return {}
    core = await _core_step(client, flow, step)
    if core is not None:
        texts = core.get("errors")
        # Core's formatter repeats the code where it has no string for it.
        return {
            name: text
            for name, text in (texts.items() if isinstance(texts, dict) else ())
            if text != errors.get(name)
        }
    return await _flow_texts(client, flow, step, "error", errors)


async def _core_description(
    client: Any, flow: FlowRef | None, step: dict[str, Any], name: str
) -> dict[str, Any] | None:
    """``{name: <Core's description of step>}``; ``{}`` when Core has none,
    ``None`` when Core's formatter is not available."""
    core = await _core_step(client, flow, step)
    if core is None:
        return None
    text = core.get("description")
    return {name: text} if isinstance(text, str) and text else {}


class ReconfigureStatus(StrEnum):
    """Outcome vocabulary for the ``ha_set_integration`` reconfigure mode.

    Ordered by how far the request got. Everything from ``APPLIED_*`` onward
    means Home Assistant committed the change, or may have, so a caller must
    not blindly retry those. Every flow also uses ``APPLIED_BUT_UNVERIFIED``
    for a submit or poll whose answer was lost.
    """

    #: The flow was aborted before any value reached Home Assistant.
    FLOW_ABORTED_BEFORE_APPLY = "flow_aborted_before_apply"
    #: Home Assistant rejected the change; nothing was committed.
    APPLY_FAILED = "apply_failed"
    #: Committed, but the flow never consumed every supplied value.
    APPLIED_BUT_INCOMPLETE = "applied_but_incomplete"
    #: Committed, and the entry reloaded cleanly.
    APPLIED_AND_VERIFIED = "applied_and_verified"
    #: Maybe committed: the answer was lost.
    APPLIED_BUT_UNVERIFIED = "applied_but_unverified"


def _parse_flow_api_error(
    api_error: HomeAssistantAPIError,
) -> dict[str, Any]:
    """Extract structured field-level info from an HA flow 4xx response.

    Home Assistant returns voluptuous validation failures during flow
    submission as either:

    - ``{"message": "User input malformed: extra keys not allowed @ data['name']"}``
      (raised before form validation, e.g. unknown field in payload)
    - ``{"errors": {"base": "..."}, "description_placeholders": {...}}``
      (per-field errors after voluptuous validation succeeds)
    - Free-form text (when the body isn't JSON).

    Returns a dict with at least:
      - ``message``: the most informative human-readable string we found.
      - ``field_errors``: dict of field-name -> error code/message, when
        the body contained an ``errors`` map. Empty dict otherwise.
      - ``raw``: the response_data dict (or ``None``) for diagnostics.
    """
    body = api_error.response_data or {}
    field_errors: dict[str, Any] = {}
    message_parts: list[str] = []

    if isinstance(body, dict):
        errors_field = body.get("errors")
        if isinstance(errors_field, dict):
            field_errors = {
                key: val for key, val in errors_field.items() if isinstance(key, str)
            }

        # HA's stock 400 carries a `message` key with the voluptuous detail.
        msg = body.get("message")
        if isinstance(msg, str) and msg.strip():
            message_parts.append(msg.strip())

        # description_placeholders sometimes carry the human-readable error.
        placeholders = body.get("description_placeholders")
        if isinstance(placeholders, dict):
            for key, val in placeholders.items():
                if isinstance(val, str) and val.strip():
                    message_parts.append(f"{key}: {val.strip()}")

    if not message_parts:
        # Fall back to the wrapper exception message ("API error: 400 - ...").
        message_parts.append(str(api_error))

    return {
        "message": " | ".join(dict.fromkeys(message_parts)),  # de-dupe, preserve order
        "field_errors": field_errors,
        "raw": body if isinstance(body, dict) else None,
    }


_FLOW_STILL_OPEN = (
    "The flow is still open: answer the step again with flow_id, giving the "
    "whole answer (nothing from the rejected one is kept), or end it with "
    "flow_id and abort=True."
)


def _build_flow_error_context(
    flow_id: str,
    status_code: int,
    domain: str | None,
    menu_choice: str | None,
    current_step: dict[str, Any],
    submitted: dict[str, Any],
    parsed_raw: dict[str, Any] | None,
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "flow_id": flow_id,
        "status_code": status_code,
        "step_id": current_step.get("step_id"),
        "submitted_keys": sorted(submitted),
    }
    if domain:
        context["domain"] = domain
    if menu_choice:
        context["menu_choice"] = menu_choice
    if parsed_raw is not None:
        context["response_body"] = parsed_raw
    return context


async def _raise_flow_api_error(
    api_error: HomeAssistantAPIError,
    *,
    flow_id: str,
    domain: str | None,
    menu_choice: str | None,
    current_step: dict[str, Any],
    submitted: dict[str, Any],
    is_reconfigure: bool = False,
) -> NoReturn:
    """Translate an HA 4xx during a flow submit into a structured ToolError.

    For 400/422 responses, parses ``response_data`` for field-level info
    via ``_parse_flow_api_error``. The rejected step's own ``data_schema``
    rides along, next to ``field_errors`` or in place of them, so the caller
    sees what Home Assistant accepts. Home Assistant keeps the flow open after
    a rejected submit, and the error says so.

    Always raises ``ToolError`` — never returns.
    """
    parsed = _parse_flow_api_error(api_error)
    field_errors = parsed["field_errors"]
    status_code = api_error.status_code or 0
    subject = f"{domain} flow" if domain else "flow"

    context = _build_flow_error_context(
        flow_id,
        status_code,
        domain,
        menu_choice,
        current_step,
        submitted,
        parsed["raw"],
    )

    suggestions: list[str] = []
    schema = current_step.get("data_schema")
    if isinstance(schema, list):
        # An options/reconfigure step's schema carries the persisted values in
        # description.suggested_value — under redact_secrets those must not
        # ride into the error context verbatim (#2157). Deep-copies, so the
        # live step is untouched.
        context["data_schema"] = (
            redact_flow_schema(schema) if redaction_enabled() else schema
        )
    if field_errors:
        # HA names fields only when the caller's input failed its schema.
        code = ErrorCode.VALIDATION_INVALID_PARAMETER
        context["field_errors"] = field_errors
        readable = ", ".join(f"{k}: {v}" for k, v in field_errors.items())
        message = f"Home Assistant rejected the {subject} step: {readable}"
        suggestions.append(
            "Fix the field(s) listed in 'field_errors' and answer the step again."
        )
    else:
        code = ErrorCode.SERVICE_CALL_FAILED
        message = (
            f"Home Assistant rejected the {subject} step "
            f"({status_code}): {parsed['message']}"
        )
        if "data_schema" in context:
            suggestions.append(
                "Inspect 'data_schema' in this error to see the fields HA expects."
            )

    if is_reconfigure:
        context["status"] = ReconfigureStatus.APPLY_FAILED
    suggestions.append(_FLOW_STILL_OPEN)

    raise_tool_error(
        create_error_response(
            code,
            message,
            suggestions=suggestions,
            context=context,
        )
    )


def _flow_failure_context(
    flow_id: str, current_step: dict[str, Any], *, is_reconfigure: bool
) -> dict[str, Any]:
    context: dict[str, Any] = {"flow_id": flow_id, "details": current_step}
    if is_reconfigure:
        context["status"] = ReconfigureStatus.APPLY_FAILED
    return context


def redacted_step(step: dict[str, Any]) -> dict[str, Any]:
    """``step`` with its form's stored secrets redacted under redact_secrets.

    A form carries the persisted values in ``suggested_value`` (#2157).
    """
    schema = step.get("data_schema")
    if isinstance(schema, list) and redaction_enabled():
        return {**step, "data_schema": redact_flow_schema(schema)}
    return step


async def raise_form_errors(
    client: Any,
    flow: FlowRef | None,
    flow_id: str,
    current_step: dict[str, Any],
    *,
    is_reconfigure: bool = False,
) -> NoReturn:
    """Raise for a form HA returned with ``errors``, with Core's text for each
    and the form's ``fields`` in the describe shape. The flow stays open."""
    # describe imports config_entry_flow, which imports this module.
    from .config_helpers.describe import compact_schema

    errors = current_step["errors"]
    context: dict[str, Any] = {
        "flow_id": flow_id,
        "step_id": current_step.get("step_id"),
        "errors": errors,
        "fields": compact_schema(current_step.get("data_schema") or []),
    }
    if is_reconfigure:
        context["status"] = ReconfigureStatus.APPLY_FAILED
    if isinstance(errors, dict):
        texts = await error_texts(client, flow, current_step)
        if warnings := texts.pop("warnings", None):
            context["warnings"] = warnings
        if texts:
            context["error_text"] = texts
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            "Form validation failed",
            suggestions=[
                "Fix the field errors and answer the step again with corrected values",
                _FLOW_STILL_OPEN,
            ],
            context=context,
        )
    )


async def abort_reason_text(
    client: Any, flow: FlowRef | None, current_step: dict[str, Any]
) -> dict[str, Any]:
    """``{"reason_text": ...}`` for an abort step, or ``{}`` without a string."""
    core = await _core_description(client, flow, current_step, "reason_text")
    if core is not None:
        return core
    return await _flow_texts(
        client, flow, current_step, "abort", {"reason_text": current_step.get("reason")}
    )


async def progress_action_text(
    client: Any, flow: FlowRef | None, current_step: dict[str, Any]
) -> dict[str, Any]:
    """``{"progress_action_text": ...}`` for a progress step, or ``{}``."""
    core = await _core_description(client, flow, current_step, "progress_action_text")
    if core is not None:
        return core
    return await _flow_texts(
        client,
        flow,
        current_step,
        "progress",
        {"progress_action_text": current_step.get("progress_action")},
    )


async def create_entry_text(
    client: Any, flow: FlowRef | None, step: dict[str, Any]
) -> dict[str, Any]:
    """``{"create_entry_text": ...}`` for a finished flow, or ``{}``."""
    core = await _core_description(client, flow, step, "create_entry_text")
    if core is not None:
        return core
    return await _flow_texts(
        client,
        flow,
        step,
        "create_entry",
        {"create_entry_text": step.get("description") or "default"},
    )


_MENU_TEXTS = {
    "menu_options": "menu_option_labels",
    "menu_option_descriptions": "menu_option_descriptions",
}


async def step_texts(
    client: Any, flow: FlowRef | None, step: dict[str, Any]
) -> dict[str, Any]:
    """Core's ``title``, ``description`` and ``submit`` label of a form or menu
    step, and a menu's option labels and descriptions, as the frontend shows
    them; a text Core ships no string for is left out. Where Home Assistant's
    own formatter runs it gives the title (the integration's name for a step
    without one), the description and the option labels."""
    step_id = step.get("step_id")
    if not isinstance(step_id, str):
        return {}
    options = menu_choices(step) if step.get("type") == "menu" else []
    core = await _core_step(client, flow, step)
    names = ("submit",) if core else ("title", "description", "submit")
    groups = ("menu_option_descriptions",) if core else tuple(_MENU_TEXTS)
    keys = {name: f"{step_id}.{name}" for name in names}
    for group in groups:
        keys.update({f"{group}.{o}": f"{step_id}.{group}.{o}" for o in options})
    texts = await _flow_texts(client, flow, step, "step", keys)
    for group in groups:
        found = {
            o: texts.pop(f"{group}.{o}") for o in options if f"{group}.{o}" in texts
        }
        if found:
            texts[_MENU_TEXTS[group]] = found
    if core:
        texts.update(
            {
                k: core[k]
                for k in ("title", "description")
                if isinstance(core.get(k), str)
            }
        )
        labels = core.get("menu_options")
        # The formatter labels an option it has no string for with its key.
        labels = {
            o: label
            for o, label in (labels.items() if isinstance(labels, dict) else ())
            if label != o
        }
        if options and labels:
            texts["menu_option_labels"] = labels
        return texts
    supplied = step.get("menu_options")
    if options and isinstance(supplied, dict):
        # A flow may label its options itself ({step_id: label}); the frontend
        # shows those labels and looks up no translation for them.
        texts["menu_option_labels"] = {
            o: label for o in options if isinstance(label := supplied[o], str)
        }
    return texts


async def raise_flow_abort(
    client: Any,
    flow: FlowRef | None,
    flow_id: str,
    current_step: dict[str, Any],
    *,
    is_reconfigure: bool = False,
) -> NoReturn:
    """Raise the structured error for an ABORT flow step."""
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            f"Flow aborted: {current_step.get('reason')}",
            context={
                **_flow_failure_context(
                    flow_id, current_step, is_reconfigure=is_reconfigure
                ),
                **await abort_reason_text(client, flow, current_step),
            },
        )
    )


def reject_reconfigure_conflicts(
    reconfigure: bool, guards: dict[str, Any], domain: str | None, enabled: bool | None
) -> None:
    """Only reconfigure takes the identity guards, and it takes no domain or enabled."""
    if reconfigure and (domain is not None or enabled is not None):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Reconfigure mode requires entry_id; do not "
                "combine it with domain or enabled",
                context={"domain": domain, "enabled": enabled},
            )
        )
    rejected = sorted(name for name, value in guards.items() if value is not None)
    if rejected and not reconfigure:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "These parameters require reconfigure=True and were rejected: "
                + ", ".join(rejected),
                suggestions=[
                    "Pass reconfigure=True to use the identity safeguards of the "
                    "official reconfigure flow."
                ],
                # Not "ignored": the call was rejected and nothing ran.
                context={"rejected_parameters": rejected},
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
                "Nothing to do — provide 'domain' to add an "
                "integration, or 'entry_id' (its options flow, or with "
                "'enabled' to enable/disable it)",
                suggestions=[
                    "Use ha_get_integration() to find valid config entry IDs",
                ],
            )
        )
