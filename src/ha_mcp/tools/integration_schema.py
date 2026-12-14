"""How a config entry's ``options`` are read and redacted.

``ha_get_integration`` opens no flow (#2987): the options flow's first step is
the integration's own code. Its form, the only place that marks which options
are passwords, is opened by ``ha_set_integration``. Without the component,
``ha_search`` still reads a helper's options from that form.
"""

from __future__ import annotations

from typing import Any

from ..redaction import (
    harvest_secret_strings,
    is_password_flow_field,
    redaction_enabled,
    sentinel_replacement,
)
from .config_entry_flow_form import iter_schema_fields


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
            harvest_secret_strings(value)
            value = sentinel_replacement(value)
        out[name] = value
    return out


def withhold_component_options(entry: dict[str, Any]) -> bool:
    """For an entry that has an options flow, or for which Core cannot say so yet
    (``config_flow_loaded: false``), replace every option value with a set/empty
    sentinel; True when it did (#2157).

    The row carries the stored options with no schema, and only the options
    flow's form marks the password fields. An entry without an options flow has
    no such markers anywhere; its options pass through and the known-value scrub
    remains the only line for them.
    """
    options = entry.get("options")
    if not isinstance(options, dict) or not options:
        return False
    if not entry.get("supports_options") and entry.get("config_flow_loaded", True):
        return False
    entry["options"] = {
        key: sentinel_replacement(value) for key, value in options.items()
    }
    return True


def entry_count(count: int) -> str:
    """``count`` as the subject of a list warning: "1 entry", "3 entries"."""
    return f"{count} entr{'y' if count == 1 else 'ies'}"


def options_unread_warning(subject: str) -> str:
    """Why a read without the ha_mcp_tools component carries no ``options``."""
    return (
        f"options of {subject} not read: Home Assistant has no read API for "
        "them, so they are read through the ha_mcp_tools custom component. "
        "Without it, ha_set_integration(entry_id=...) starts the entry's "
        "options flow, which runs the integration's own code and shows "
        "them in its forms."
    )


def options_withheld_warning(subject: str) -> str:
    """Why redact_secrets replaced every option value of ``subject``."""
    return (
        f"redact_secrets: every option value of {subject} was redacted, since "
        "only the options flow's form tells the password fields apart. "
        "For an entry Home Assistant has set up, "
        "ha_set_integration(entry_id=...) starts that flow, which runs the "
        "integration's own code, and redacts only those fields."
    )
