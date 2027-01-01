"""Runtime control of automations, apart from their stored config.

``ha_config_set_automation`` turns an automation on or off and runs its
actions (``automation.trigger``) here, alone or after a config write, and runs
actions it does not store, as the automation editor's Run on one action does
(Core's ``execute_script``). The config-write path also calls
``resolve_post_write_entity`` here after every write, for the entity its reply,
wait, category and runtime changes use.
"""

import logging
from typing import Any

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
    HomeAssistantError,
)
from ..errors import ErrorCode, create_error_response
from .frontend_text import frontend_text, note_not_set_up
from .helpers import (
    exception_to_structured_error,
    note_unread,
    raise_tool_error,
    read_or_warn,
    step_error,
)
from .response_helpers import warn_ignored
from .script_sequence_run import run_script_sequence
from .ws_waiters import wait_for_automation_entity_by_unique_id

logger = logging.getLogger(__name__)


async def run_automation_sequence(
    client: Any,
    run_sequence: list[dict[str, Any]] | None,
    variables: dict[str, Any] | None,
    ignored: dict[str, bool],
    **other_arguments: Any,
) -> dict[str, Any]:
    """Run actions without storing them.

    Refuses variables without run_sequence, and any other write or runtime
    argument (``other_arguments``, None when not given). The run does not use
    the ``ignored`` arguments; each one given is named in a warning.
    """
    given = [name for name, value in other_arguments.items() if value is not None]
    if run_sequence is None or given:
        problem = (
            "variables only apply with run_sequence"
            if run_sequence is None
            else f"run_sequence cannot be combined with {', '.join(given)}"
        )
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                problem,
                suggestions=[
                    (
                        "Pass run_sequence alone, with variables for what its actions "
                        "read; write or run the automation itself in a separate call"
                    )
                ],
                context={"action": "run_sequence"},
            )
        )
    ran = await run_script_sequence(client, run_sequence, variables)
    warn_ignored(
        ran,
        [name for name, passed in ignored.items() if passed],
        "run_sequence runs the actions on their own, outside the stored automation",
    )
    return ran


async def resolve_post_write_entity(
    client: Any,
    config_id: str | None,
    entity_id: str | None,
    wait: bool,
    response: dict[str, Any],
    category: str | None = None,
) -> str | None:
    """Resolve a config id's entity after a write when registration may lag.

    A ``category`` needs the entity also without ``wait``: it is looked up unless
    the write did, and ``entity_not_verified`` says that none was found."""
    # Why the write's own check got no answer (upsert_automation_config).
    lost = response.pop("entity_check_error", None)
    needed = category is not None and not response.get("entity_not_verified")
    if (
        (wait or needed)
        and not entity_id
        and config_id
        and not config_id.startswith("automation.")
    ):
        try:
            found = await wait_for_automation_entity_by_unique_id(client, config_id)
            if found is None and category is not None:
                response["entity_not_verified"] = True
            return found
        except HomeAssistantError as e:
            lost = e
    if lost:
        # Nobody looked, so "the entity was not found" would name wrong causes.
        response.pop("entity_not_verified", None)
        warnings = response.setdefault("warnings", [])
        note_unread(warnings, f"the entity of automation '{config_id}'", lost)
    return entity_id


async def _resolve_runtime_target(
    client: Any, target: str, response: dict[str, Any]
) -> str | None:
    """Resolve the entity to receive a runtime change (enabled / run_actions)."""
    if target.startswith("automation."):
        return target
    # A config write reloads the automation and replaces its entity when the
    # config changed (or creates it), so poll even when the caller passed
    # wait=False.
    return await resolve_post_write_entity(client, target, None, True, response)


# Standalone runtime calls raise on a service failure; after a config write the
# same failure is a field of the reply because the write already landed.
_STANDALONE_RUNTIME_ACTIONS = ("set_enabled", "run_actions")


async def _set_automation_enabled(client: Any, entity_id: str, enabled: bool) -> Any:
    """Set an automation's runtime enabled state through Home Assistant."""
    service = "turn_on" if enabled else "turn_off"
    return await client.call_service("automation", service, {"entity_id": entity_id})


async def apply_runtime_state(
    client: Any,
    response: dict[str, Any],
    entity_id: str | None,
    enabled: bool | None,
    wait: bool,
    *,
    target: str | None = None,
    run_actions: bool = False,
) -> str | None:
    """Apply enabled and then run_actions without touching the stored config.

    Resolves ``entity_id`` from ``target`` when it is None. On a
    standalone call a service failure raises a ToolError, except a failed
    run after ``enabled`` landed in the same call, and a run that outlasts
    the request (it goes on, ``actions_triggered`` is None); those, and any
    failure after a config write, are an error field of the reply. Returns
    the resolved entity_id.
    """
    if enabled is None and not run_actions:
        return entity_id
    if entity_id is None and target:
        entity_id = await _resolve_runtime_target(client, target, response)
    if entity_id is None:
        if enabled is not None:
            response["enabled_requested"] = enabled
            response["enabled_applied"] = False
        if run_actions:
            response["actions_triggered"] = False
        if response.get("action") in _STANDALONE_RUNTIME_ACTIONS:
            response["entity_not_verified"] = True
            key = "ui.panel.lovelace.warning.entity_not_found"
            if missing := await frontend_text(client, key, entity=str(target)):
                response.setdefault("warnings", []).append(missing)
        else:
            await note_not_set_up(client, response, "automation")
        return None
    if enabled is not None:
        await _apply_enabled_state(client, response, entity_id, enabled, target=target)
    if run_actions:
        await _run_automation_actions(client, response, entity_id, target=target)
    return entity_id


async def _apply_enabled_state(
    client: Any,
    response: dict[str, Any],
    entity_id: str,
    enabled: bool,
    *,
    target: str | None = None,
) -> None:
    """Turn the resolved automation on or off, then report the state it has."""
    try:
        await _set_automation_enabled(client, entity_id, enabled)
    except (
        HomeAssistantAPIError,
        HomeAssistantAuthError,
        HomeAssistantCommandError,
        HomeAssistantConnectionError,
    ) as exc:
        if response.get("action") in _STANDALONE_RUNTIME_ACTIONS:
            exception_to_structured_error(
                exc,
                context={
                    "action": "set_enabled",
                    "automation_id": target,
                    "entity_id": entity_id,
                    "enabled": enabled,
                },
            )
        logger.warning(
            "Enabled state not applied to %s after config write: %s",
            entity_id,
            exc,
        )
        response["enabled_requested"] = enabled
        response["enabled_applied"] = False
        response["enabled_error"] = step_error(exc)
        return
    response["enabled"] = enabled
    response["enabled_applied"] = True
    await _verify_enabled_state(client, response, entity_id, enabled)


async def _run_automation_actions(
    client: Any,
    response: dict[str, Any],
    entity_id: str,
    *,
    target: str | None = None,
) -> None:
    """Run the automation's actions now via automation.trigger."""
    try:
        await client.call_service("automation", "trigger", {"entity_id": entity_id})
    except (
        HomeAssistantAPIError,
        HomeAssistantAuthError,
        HomeAssistantCommandError,
        HomeAssistantConnectionError,
    ) as exc:
        # Core answers once the run has ended, so a run that outlasts the
        # request's timeout goes on.
        timed_out = getattr(exc, "timed_out", False)
        # With enabled in the same standalone call, the state change has
        # already landed, so a failed run is a partial success, not an error.
        if response.get("action") == "run_actions" and not timed_out:
            exception_to_structured_error(
                exc,
                context={
                    "action": "run_actions",
                    "automation_id": target,
                    "entity_id": entity_id,
                },
            )
        logger.warning("Actions not run for %s after config write: %s", entity_id, exc)
        response["actions_triggered"] = None if timed_out else False
        response["actions_error"] = step_error(exc)
        return
    response["actions_triggered"] = True


async def _verify_enabled_state(
    client: Any, response: dict[str, Any], entity_id: str, enabled: bool
) -> None:
    """Report the state the automation has now: Core answers the service call
    after writing it, and answers alike when it skipped an automation that is
    unavailable because its config failed validation."""
    warnings: list[str] = response.pop("warnings", [])
    state = await read_or_warn(
        client.get_entity_state(entity_id),
        None,
        warnings,
        f"{entity_id}'s state",
        after_write=True,
    )
    if warnings:
        response["warnings"] = warnings
    if state is not None:
        response["state"] = state.get("state")
        response["enabled_applied"] = state.get("state") == ("on" if enabled else "off")
        if not response["enabled_applied"]:
            del response["enabled"]
            response["enabled_requested"] = enabled
