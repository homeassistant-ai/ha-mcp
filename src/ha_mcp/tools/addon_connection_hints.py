"""Failure guidance for Supervisor calls and the app HTTP and WebSocket proxies."""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from .._vendor.fastmcp.exceptions import ToolError
from ..client.rest_client import HomeAssistantClient
from ..errors import ErrorCode
from .helpers import structured_error_body, tool_error_from_response

_SUPERVISOR_AVAILABILITY_SUGGESTION = (
    "Check Home Assistant connection and Supervisor availability"
)
_APP_SUPPORT_SUGGESTION = "Check that this installation supports apps (add-ons)."


def supervisor_error_parts(error: ToolError) -> tuple[str | None, str | None, str]:
    """Read the code, write outcome, and original Supervisor detail from a tool error."""
    raw = str(error)
    try:
        payload = json.loads(raw)
    except ValueError:
        return None, None, raw
    if not isinstance(payload, dict):
        return None, None, raw
    details = payload.get("error")
    if not isinstance(details, dict):
        return None, payload.get("outcome"), raw
    return (
        details.get("code"),
        payload.get("outcome"),
        str(details.get("details") or details.get("message") or raw),
    )


@contextmanager
def errors_with_app_state(addon: dict[str, Any]) -> Iterator[None]:
    """Add the state Supervisor reports for the app to each tool error raised
    inside: a stopped app can fail like one that is merely unreachable."""
    try:
        yield
    except ToolError as exc:
        payload = structured_error_body(exc)
        if payload is None:
            raise
        payload["state"] = addon.get("state")
        raise tool_error_from_response(payload) from exc


def add_supervisor_error_suggestions(error_details: dict[str, Any]) -> None:
    """Add Supervisor guidance to a failed call's error; a refused token says
    nothing about app support, so it gets none."""
    code = str(error_details.get("code", ""))
    if code == ErrorCode.RESOURCE_NOT_FOUND.value:
        error_details["suggestion"] = _SUPERVISOR_AVAILABILITY_SUGGESTION
        error_details["suggestions"] = [_SUPERVISOR_AVAILABILITY_SUGGESTION]
    if not code.startswith("AUTH_"):
        error_details["suggestions"] = [
            *error_details.get("suggestions", []),
            _APP_SUPPORT_SUGGESTION,
        ]


def addon_connection_failure_suggestions(
    client: HomeAssistantClient,
    port: int | None,
    slug: str,
    *,
    timed_out: bool = False,
) -> list[str]:
    """Reserve listener setup advice for connection failures, not timeouts."""
    if timed_out:
        return [
            "Check app logs for slow or blocked operations. The operation may "
            + "still be running; check its status before retrying.",
        ]
    if port:
        suggestions = [
            f"Check ha_get_app(slug='{slug}'): app (add-on) running and service "
            + f"listening on internal port {port}. Bridge-network apps do not need "
            + "a published host port. Check app logs for listener failures.",
        ]
        if port == 6052 and slug.rsplit("_", 1)[-1] in {
            "esphome",
            "esphome-beta",
            "esphome-dev",
        }:
            suggestions.append(
                "For ESPHome: enable its dashboard port under Configuration > "
                "Network and leave_front_door_open, then restart. This enables its "
                "direct listener without authentication; get explicit user approval "
                "before enabling it."
            )
        return [
            *suggestions,
            "Direct-port access requires the MCP host to share Home "
            + "Assistant's container network. On PyPI/uvx installs, drop "
            + "the 'port' parameter to route through Ingress instead.",
        ]
    return [
        f"Verify Home Assistant is reachable at {client.base_url}",
        "Check network connectivity from the MCP host to HA Core",
    ]


def refusal_names_a_repository(detail: str, repos: list[dict[str, Any]]) -> bool:
    """Whether Supervisor's refusal names one of the store's built-in
    repositories, which it holds under a name, not a URL: it resolves an alias
    of one (the official apps repository's URLs to ``core``) and refuses the
    add by that name. A held URL can appear in any refusal (git's own error
    quotes the command), so URLs do not count."""
    names = [row.get("source") for row in repos]
    return any(
        isinstance(name, str)
        and name
        and "/" not in name
        and re.search(rf"(?<![\w./:#-]){re.escape(name)}(?![\w./:#-])", detail)
        for name in names
    )
