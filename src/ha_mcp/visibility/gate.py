"""Whether the component's visibility filter applies, from the operator's config."""

from __future__ import annotations

import asyncio
from typing import Any, NoReturn

from ..errors import ErrorCode, create_error_response
from . import resolver
from .model import VisibilityWire


async def component_visibility_state() -> tuple[bool, VisibilityWire | None, bool]:
    """Load the visibility config once and report ``(active, wire, enforce)``
    for a call the component serves.

    Active is :attr:`VisibilityConfig.may_hide`: the component judges the
    dimensions itself. A load error reports ``(True, None, True)``: there is
    no config to send, and the caller says so.
    """
    try:
        config = await asyncio.to_thread(
            resolver.load_visibility_config, resolver.get_data_dir()
        )
    except Exception:  # noqa: BLE001
        return True, None, True
    active = config.may_hide
    return active, config.to_wire(), active and config.enforce


def _raise_unresolved() -> NoReturn:
    """Fail closed before dispatch without naming any hidden entity."""
    from ..tools.helpers import raise_tool_error

    raise_tool_error(
        create_error_response(
            ErrorCode.ENTITY_VISIBILITY_ENFORCED,
            "The service target could not be checked against the entity visibility "
            "filter, so nothing was dispatched.",
            suggestions=[
                "Retry the call once the visibility filter resolves cleanly",
                "Fix the entity visibility configuration or component state",
            ],
            context={"visibility_enforced": True},
        )
    )


async def load_service_target_hidden(
    client: Any, *, legacy_no_component: bool = False
) -> set[str]:
    """The hidden entity IDs a service target must leave out, strictly.

    Filter inactive: an empty set. An active filter on a no-component legacy
    call only applies in enforce mode (where the inbound middleware already
    protects explicit entity IDs, but not scope expansion). A resolution
    failure fails closed: nothing dispatches.
    """
    active, wire, enforce = await component_visibility_state()
    if not active:
        return set()
    if legacy_no_component and not enforce:
        return set()
    if wire is None:
        _raise_unresolved()
    from ..client.rest_client import HomeAssistantClient
    from ..tools.component_api import component_absent

    registry_result: Any = None
    states_result: Any = None
    if isinstance(client, HomeAssistantClient) and component_absent(client):
        fetched = await asyncio.gather(
            client.get_states(),
            client.send_websocket_message({"type": "config/entity_registry/list"}),
            return_exceptions=True,
        )
        states_result, registry_result = fetched
        if isinstance(states_result, BaseException):
            _raise_unresolved()
        if isinstance(registry_result, BaseException):
            registry_result = None
    try:
        hidden, _warnings = await resolver.load_hidden_set(
            registry_result, states_result, client, strict=True
        )
    except resolver.VisibilityDataUnavailable:
        _raise_unresolved()
    except Exception as exc:  # fail closed, keep component refusals
        from ha_mcp._vendor.fastmcp.exceptions import ToolError

        if isinstance(exc, ToolError):
            raise
        _raise_unresolved()
    return hidden
