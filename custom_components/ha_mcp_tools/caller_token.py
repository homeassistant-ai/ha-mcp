"""The caller-token gate: only ha-mcp's own calls reach the file services."""

from __future__ import annotations

import secrets
from typing import Any

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.script import script_stack_cv

from .const import DOMAIN

# ha-mcp injects this field in every service call except the get_caller_token
# bootstrap; non-ha-mcp callers (HA UI, automations, other integrations, the
# ha_call_service LLM bypass) omit it. Non-admin users are already refused by
# the admin-only service registration; admin and no-user-context callers
# without the token are rejected with a structured unauthorized response by
# every handler except that bootstrap. A script or automation run is refused
# by every handler, the bootstrap included, even when it holds the token.
CALLER_TOKEN_FIELD = "_ha_mcp_token"
HASS_DATA_TOKEN_KEY = "caller_token"


def unauthorized_response(service_name: str, **extra: Any) -> dict[str, Any]:
    """Structured 'unauthorized' response.

    ha-mcp clients detect this via ``error_code == "unauthorized"`` and
    re-fetch the token before retrying.
    """
    return {
        "success": False,
        "error": (
            f"Unauthorized: {DOMAIN}.{service_name} answers only the ha-mcp "
            "server's own calls, which carry its caller token. Scripts, "
            "automations and other callers cannot call it."
        ),
        "error_code": "unauthorized",
        **extra,
    }


def in_script_run() -> bool:
    """Whether the call comes from a script or automation run.

    Core keeps the stack of running scripts in ``script_stack_cv`` for every
    run, whoever started it, so this holds even when an administrator's call
    starts the script and the call carries their context.
    """
    return bool(script_stack_cv.get())


def caller_token_ok(hass: HomeAssistant, call: ServiceCall) -> bool:
    """Return True if ha-mcp itself presented the configured token."""
    if in_script_run():
        return False
    domain_data = hass.data.get(DOMAIN)
    expected = (
        domain_data.get(HASS_DATA_TOKEN_KEY) if isinstance(domain_data, dict) else None
    )
    presented = call.data.get(CALLER_TOKEN_FIELD)
    # token_urlsafe(32) is 256-bit; the timing-side-channel risk is already
    # negligible, but secrets.compare_digest is the right reflex regardless.
    if not isinstance(expected, str) or not isinstance(presented, str):
        return False
    return secrets.compare_digest(expected, presented)
