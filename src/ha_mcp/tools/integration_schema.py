"""The flow preview of ``ha_get_integration`` and how an entry's ``options``
are read and redacted.

``include_flow`` starts the entry's options, reconfigure or subentry flow,
returns Home Assistant's step as ``flow_preview`` and aborts the flow
(``integration_flow_steps.preview_flow``). Without that parameter a read opens
no flow (#2987): the flow's first step is the integration's own code.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..redaction import (
    harvest_secret_strings,
    is_password_flow_field,
    is_sentinel,
    redact_options_by_flow_schema,
    redaction_enabled,
    sentinel_replacement,
)
from .config_entry_flow_form import iter_schema_fields
from .helpers import validate_identifier_not_empty
from .integration_flow_steps import (
    FlowTarget,
    options_target,
    preview_flow,
    reconfigure_target,
    step_response,
    subentry_target,
)

FlowPreview = Literal["options", "reconfigure", "subentry"]


def options_from_form_flow(flow: dict[str, Any]) -> dict[str, Any]:
    """``{field: current value}`` from Core's raw REST options form: the read
    of an entry's options on an installation without the component, where Core
    serves no other read of them.

    Each field's ``description.suggested_value`` is the stored option (issue
    #1575), then ``default`` or a constant's ``value``; a section's fields are
    flattened. Password fields come back as set/empty sentinels under
    redact_secrets (#2157).
    """
    out: dict[str, Any] = {}
    redact = redaction_enabled()
    for field in iter_schema_fields(flow.get("data_schema")):
        name = field.get("name")
        if name is None:
            continue
        description = field.get("description")
        value = (
            description.get("suggested_value")
            if isinstance(description, dict)
            else None
        )
        if value is None:
            value = field.get("default", field.get("value"))
        if value is None:
            continue
        if redact and is_password_flow_field(field):
            # A previewed step is redacted already: its sentinel is no secret.
            if not is_sentinel(value):
                harvest_secret_strings(value)
                value = sentinel_replacement(value)
        out[name] = value
    return out


def withhold_component_options(entry: dict[str, Any]) -> bool:
    """For an entry that has an options flow, replace every option value with
    a set/empty sentinel; True when it did (#2157).

    The component row carries raw persisted options with no schema, and the
    password markers exist only in the options flow's form. Without that form
    the password fields cannot be told apart, so this fails closed. Entries
    without an options flow carry no password markers anywhere; their options
    pass through and the known-value scrub remains the only line for them.
    """
    options = entry.get("options")
    if not isinstance(options, dict) or not options:
        return False
    if not entry.get("supports_options"):
        return False
    entry["options"] = {
        key: sentinel_replacement(value) for key, value in options.items()
    }
    return True


def _form_fields(step: dict[str, Any] | None) -> list[Any] | None:
    """A form step's fields: Core's formatted ``fields``, or the raw REST
    ``data_schema`` without the component."""
    if not step or step.get("type") != "form":
        return None
    fields = step.get("fields", step.get("data_schema"))
    return fields if isinstance(fields, list) and fields else None


def redact_options_by_form(
    entry: dict[str, Any], step: dict[str, Any] | None, warnings: list[str]
) -> None:
    """Redact component-served options by the options flow's previewed step
    (#2157); with no form fields to classify them, withhold every value."""
    fields = _form_fields(step)
    if fields is not None:
        entry["options"] = redact_options_by_flow_schema(entry.get("options"), fields)
    elif withhold_component_options(entry):
        warnings.append(
            f"redact_secrets: no options form readable for {entry.get('entry_id')}"
            " — every option value was redacted (the password fields cannot "
            "be told apart without it)"
        )


def entry_count(count: int) -> str:
    """``count`` as the subject of a list warning: "1 entry", "3 entries"."""
    return f"{count} entr{'y' if count == 1 else 'ies'}"


def options_unread_warning(subject: str) -> str:
    """Why a read without the ha_mcp_tools component carries no ``options``."""
    return (
        f"options of {subject} not read: Home Assistant has no read API for "
        "them, so they are read through the ha_mcp_tools custom component. "
        "Without it, ha_get_integration(entry_id=..., include_flow='options') "
        "reads them from the entry's options form; that starts the "
        "integration's own flow code."
    )


def options_withheld_warning(subject: str) -> str:
    """Why redact_secrets replaced every option value of ``subject``."""
    return (
        f"redact_secrets: every option value of {subject} was redacted, since "
        "only the options flow's form tells the password fields apart. "
        "ha_get_integration(entry_id=..., include_flow='options') reads that "
        "form and redacts only those fields; that starts the integration's "
        "own flow code."
    )


async def _preview_target(
    client: Any,
    entry_id: str,
    include_flow: FlowPreview,
    subentry_type: str | None,
    subentry_id: str | None,
) -> FlowTarget:
    if include_flow == "options":
        return await options_target(client, entry_id)
    if include_flow == "reconfigure":
        return await reconfigure_target(client, entry_id)
    subentry_type = validate_identifier_not_empty(
        subentry_type,
        "subentry_type",
        suggestions=[
            (
                "include_flow='subentry' needs subentry_type: one of the entry's "
                "supported_subentry_types, or a subentry's subentry_type "
                "(include_subentries=True)."
            )
        ],
    )
    return await subentry_target(client, entry_id, subentry_type, subentry_id)


def _core_refusal(error: ToolError) -> str | None:
    """Home Assistant's own text when ``error`` is its refusal of a flow
    call (the driver adds ``core_error`` to those and to nothing else)."""
    try:
        body = json.loads(str(error))
    except ValueError:
        return None
    if not isinstance(body, dict) or "core_error" not in body:
        return None
    return str((body.get("error") or {}).get("message"))


async def attach_flow_preview(
    client: Any,
    resp: dict[str, Any],
    entry_id: str,
    include_flow: FlowPreview,
    *,
    subentry_type: str | None,
    subentry_id: str | None,
) -> dict[str, Any] | None:
    """Start the flow, put Home Assistant's step in ``resp["flow_preview"]``
    (``later_forms`` beside it where Core declares them), abort the flow.
    Returns the step; ``None`` with a warning when Home Assistant refuses to
    start the flow, so the entry read is kept."""
    target = await _preview_target(
        client, entry_id, include_flow, subentry_type, subentry_id
    )
    try:
        outcome = await preview_flow(client, target)
    except ToolError as refused:
        if (reason := _core_refusal(refused)) is None:
            raise
        resp.setdefault("warnings", []).append(
            f"flow_preview not read: Home Assistant did not start the "
            f"{include_flow} flow: {reason}"
        )
        return None
    shown = await step_response(client, target, outcome)
    resp["flow_preview"] = outcome.step
    if later_forms := shown.get("later_forms"):
        resp["later_forms"] = later_forms
    if warnings := shown.get("warnings"):
        resp.setdefault("warnings", []).extend(warnings)
    return outcome.step
