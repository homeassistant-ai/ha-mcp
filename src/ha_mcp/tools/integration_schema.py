"""How a config entry's ``options`` are read and redacted, and how its options
form is read.

``ha_get_integration`` opens no flow (#2987): the options flow's first step is
the integration's own code. An integration whose config flow is schema-based
declares its forms, and those mark the password fields. Any other form, and one
built while the flow runs, is seen only by starting the flow, which
``ha_set_integration`` does. Without the component, ``ha_search`` still reads a
helper's options from the options flow's form.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from .._vendor.fastmcp.exceptions import ToolError
from ..errors import ErrorCode, create_error_response
from ..redaction import (
    is_password_flow_field,
    iter_flow_fields,
    redact_flow_value,
    redact_password_values,
    redaction_enabled,
    sentinel_replacement,
)
from .component_api import ask_component
from .config_entry_flow_errors import redacted_step
from .config_entry_flow_form import iter_schema_fields
from .helpers import extract_tool_error_message, raise_tool_error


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
        out[name] = redact_flow_value(field, value) if redact else value
    return out


async def redact_component_options(
    client: Any, entries: list[dict[str, Any]], entry_id: str | None = None
) -> list[str]:
    """Redact the stored options of component rows (#2157); the warnings for
    values that were withheld without knowing that they are passwords, about
    ``entry_id`` or the number of entries.

    The fields a declared config or options form marks as passwords are
    redacted. Every value is withheld while Core has not loaded the config flow
    or when the forms could not be read. The options no declared form names are
    withheld when Core builds the form of a declared step while the flow runs, or
    when the entry has an options flow but no form of it or of the config flow
    can be read without starting it. An entry with neither such forms nor an
    options flow passes through: the known-value scrub is the only line for it.
    """
    if not redaction_enabled():
        return []
    warnings: list[str] = []
    forms: dict[str, list[dict[str, Any]] | None] = {}
    not_loaded = undeclared = 0
    for entry in entries:
        options = entry.get("options")
        if not isinstance(options, dict) or not options:
            continue
        if not entry.get("config_flow_loaded", True):
            entry["options"] = _withhold(options, options)
            not_loaded += 1
            continue
        domain = entry["domain"]
        if domain not in forms:
            forms[domain] = await _declared_forms(client, domain, warnings)
        steps = forms[domain]
        if steps is None:
            entry["options"] = _withhold(options, options)
            continue
        fields = [
            f for step in steps for f in iter_flow_fields(step.get("data_schema"))
        ]
        if any(step.get("schema_from_answers") for step in steps) or (
            not steps and entry.get("supports_options")
        ):
            # A form not read may mark a key that none of the others has.
            withheld = options.keys() - {f.get("name") for f in fields}
            undeclared += bool(withheld)
            options = _withhold(options, withheld)
        entry["options"] = redact_password_values(
            options, {f.get("name") for f in fields if is_password_flow_field(f)}
        )
    if not_loaded:
        warnings.append(_not_loaded_warning(entry_id or entry_count(not_loaded)))
    if undeclared:
        warnings.append(_undeclared_warning(entry_id or entry_count(undeclared)))
    return warnings


async def _declared_forms(
    client: Any, domain: str, warnings: list[str]
) -> list[dict[str, Any]] | None:
    """The steps of both flows that store ``domain``'s options, empty when the
    component finds none; ``None``, with a warning, when reading them failed."""
    try:
        return [
            step
            for flow in ("config", "options")
            for step in await _declared_steps(client, domain, flow)
        ]
    except ToolError as err:
        warnings.append(
            f"redact_secrets: every option value of {domain} was redacted: the "
            "forms that mark its password fields were not read: "
            f"{extract_tool_error_message(err)}"
        )
        return None


async def _declared_steps(client: Any, domain: str, flow: str) -> list[dict[str, Any]]:
    """The declared steps of ``domain``'s ``flow``, empty when the component
    finds none, as for a schema-based options flow beside a plain config flow.

    For an entry the component has read. Under ``legacy_component_fallback`` a
    command that then fails is answered with ``None``, which says nothing about
    the forms, so it is raised here.
    """
    outline = await ask_component(client, "flow_outline", domain=domain, flow=flow)
    if outline is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.COMPONENT_COMMAND_FAILED,
                "ha_mcp_tools/flow_outline failed (see the server log)",
            )
        )
    return outline.get("steps") or []


def _withhold(options: dict[str, Any], keys: Collection[str]) -> dict[str, Any]:
    """``options`` with the value of each of ``keys`` as a set/empty sentinel."""
    return {
        key: sentinel_replacement(value) if key in keys else value
        for key, value in options.items()
    }


def declared_form(step: dict[str, Any]) -> dict[str, Any]:
    """A step of :func:`flow_outline` as it is shown to a caller."""
    form = dict(step)
    if form.pop("schema_from_answers", False):
        form["fields_depend_on_answers"] = True
    return redacted_step(form)


async def attach_options_form(client: Any, resp: dict[str, Any]) -> None:
    """Add the options form Core declares for the entry, read without a flow."""
    entry = resp["entry"]
    steps: list[dict[str, Any]] = []
    if "options" not in entry:
        # Core's own row: its supports_options is no answer for a flow not loaded.
        reason = "it is read through the ha_mcp_tools custom component"
    elif not entry.get("config_flow_loaded", True):
        reason = (
            "Home Assistant has not loaded the integration's config flow "
            "(config_flow_loaded: false)"
        )
    elif not entry.get("supports_options"):
        reason = "the entry has no options flow"
    else:
        reason = (
            "it cannot be read without starting the options flow. " + _OPEN_THE_FORM
        )
        try:
            steps = await _declared_steps(client, entry["domain"], "options")
        except ToolError as err:
            reason = extract_tool_error_message(err)
    if steps:
        resp["options_form"] = [declared_form(step) for step in steps]
    else:
        resp.setdefault("warnings", []).append(f"options_form not returned: {reason}.")


# Core's start-flow tool refuses the options flow of an entry that is not loaded.
_OPEN_THE_FORM = (
    "For an entry in state loaded that has an options flow, "
    "ha_set_integration(entry_id=...) starts it, which runs the integration's "
    "own code, and returns its form"
)


def entry_count(count: int) -> str:
    """``count`` as the subject of a list warning: "1 entry", "3 entries"."""
    return f"{count} entr{'y' if count == 1 else 'ies'}"


def options_unread_warning(subject: str) -> str:
    """Why a read without the ha_mcp_tools component carries no ``options``."""
    return (
        f"options of {subject} not read: Home Assistant has no read API for "
        "them, so they are read through the ha_mcp_tools custom component. "
        "Without it, ha_set_integration(entry_id=...) starts the options "
        "flow of an entry that has one, which runs the integration's own "
        "code and shows them in its forms."
    )


def _not_loaded_warning(subject: str) -> str:
    return (
        f"redact_secrets: every option value of {subject} was redacted: Home "
        "Assistant has not loaded the integration's config flow "
        "(config_flow_loaded: false), and only its forms tell the password "
        "fields apart. It loads it when it sets the entry up; a disabled entry "
        "has to be enabled for that."
    )


def _undeclared_warning(subject: str) -> str:
    return (
        f"redact_secrets: option values of {subject} were redacted that no "
        "form Home Assistant could read in advance names, so they may be "
        f"passwords. {_OPEN_THE_FORM}, where only the password fields are "
        "redacted; an option that form has no field for is not shown there."
    )
