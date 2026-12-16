"""Which of ``ha_get_integration``'s parameters each of its modes uses.

A parameter the mode does not use is named in a warning (``query`` and
``category`` without ``catalog`` are refused instead). ``include_options`` and
``include_flows`` count as used with an ``entry_id``, whose read always carries
both.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

_DIAGNOSTICS = {
    "device_id",
    "diagnostics_fields",
    "diagnostics_truncate_at_bytes",
    "diagnostics_data_path",
    "diagnostics_data_offset",
    "diagnostics_data_limit",
}
# Each mode: what it is called in the warning, and the parameters it uses.
_MODES: dict[str, tuple[str, set[str]]] = {
    "catalog": (
        "catalog=True searches what can be set up, not what is configured",
        {"catalog", "category", "query", "offset"},
    ),
    "list": (
        "entry_id was not set (list mode)",
        {
            "limit",
            "offset",
            "domain",
            "integration_type",
            "include_options",
            "include_flows",
        },
    ),
    "entry": (
        "entry_id reads one entry, not the list",
        {
            "entry_id",
            "include_options",
            "include_options_form",
            "include_flows",
            "include_subentries",
            "include_diagnostics",
            "include_ws_commands",
            "include_related",
            "include_health",
            *_DIAGNOSTICS,
        },
    ),
}


def given_params(tool: Callable[..., Any], values: dict[str, Any]) -> dict[str, Any]:
    """The arguments of a call that differ from ``tool``'s defaults. A null is
    no value: some clients send one for every parameter left out."""
    return {
        name: values[name]
        for name, parameter in inspect.signature(tool).parameters.items()
        if values[name] is not None and values[name] != parameter.default
    }


def warn_unused(response: dict[str, Any], mode: str, given: dict[str, Any]) -> None:
    """Name in ``response`` the given parameters ``mode`` does not use."""
    reason, used = _MODES[mode]
    unused = {reason: [name for name in given if name not in used]}
    if mode == "entry" and not given.get("include_diagnostics"):
        unused["include_diagnostics was not set"] = [
            name for name in given if name in _DIAGNOSTICS
        ]
    for why, names in unused.items():
        if names:
            response.setdefault("warnings", []).append(
                f"{', '.join(names)} ignored: {why}"
            )
