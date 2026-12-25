"""Resolve scene and script storage keys to their registry entity IDs."""

import asyncio
import logging
import time
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantAdminRequiredError,
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .component_config_reads import fetch_entity_lookup_via_component
from .core_refusals import later_write_warning
from .helpers import (
    exception_to_structured_error,
    extract_structured_error_reason,
    extract_tool_error_message,
    raise_tool_error,
)
from .integration_ws_commands import raise_unanswered
from .no_component import no_component_only
from .scene_checks import turn_on_scene
from .ws_waiters import REGISTER_TIMEOUT

logger = logging.getLogger(__name__)

# A bounded registration budget, not a fixed delay: existing entries return on
# the first lookup. Keep this separate from the subsequent state-availability
# wait, which cannot discover a name-derived or registry-renamed entity ID.
RESOLVE_TIMEOUT = 5.0


@no_component_only
def _matching_entity_id(
    entries: list[dict[str, Any]], storage_key: str, domain: str
) -> str | None:
    """UI scenes belong to platform homeassistant; scripts belong to script."""
    platform = "homeassistant" if domain == "scene" else "script"
    for entry in entries:
        entity_id = entry.get("entity_id") or ""
        if (
            entry.get("unique_id") == storage_key
            and entry.get("platform") == platform
            and entity_id.startswith(f"{domain}.")
        ):
            return str(entity_id)
    return None


LOOKUP_ERRORS = (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)


async def script_entity_id(
    client: Any, script_id: str, storage_key: str | None = None
) -> str | None:
    """The entity of the script ``script_id`` names, matched by its storage
    key: a renamed script's entity is not ``script.<key>``, and an
    unregistered ``script.<x>`` names the script stored under ``<x>``.
    None: the registry has no entity for the key. A failed registry read
    raises."""
    bare_id = script_id.removeprefix("script.")
    storage_key = storage_key or await client._resolve_script_id(script_id)
    if storage_key != bare_id:
        # Only the registry entry of script.<bare_id> resolves to another
        # key (HomeAssistantClient._resolve_script_id).
        return f"script.{bare_id}"
    # No guess: script.<key> can be another script's entity, and Core
    # registers every loaded script under its key.
    return await lookup_entity_id(client, storage_key, "script")


async def script_entity_or_warning(
    client: Any,
    script_id: str,
    storage_key: str | None,
    warnings: list[str],
    failure: str,
) -> str | None:
    """:func:`script_entity_id`, with a failed lookup added to ``warnings``
    as ``"<failure> for <script_id>: <error>"`` and None returned."""
    try:
        return await script_entity_id(client, script_id, storage_key)
    except LOOKUP_ERRORS as e:
        warnings.append(f"{failure} for {script_id}: {e}")
        return None
    except ToolError as failed:  # the component's own error
        warnings.append(
            f"{failure} for {script_id}: {extract_tool_error_message(failed)}"
        )
        return None


async def lookup_entity_id(client: Any, storage_key: str, domain: str) -> str | None:
    """One lookup without retry; without a component, Core's own registry
    reads. None: the registry has no entry for the key. A
    failed registry read raises; no id is constructed."""
    matches = await fetch_entity_lookup_via_component(
        client, storage_key, domain=domain, config_item=True
    )
    if matches is None:
        return await _core_lookup_entity_id(client, storage_key, domain)
    return str(matches[0]["entity_id"]) if matches else None


@no_component_only
async def _core_lookup_entity_id(
    client: Any, storage_key: str, domain: str
) -> str | None:
    if domain == "script":
        try:
            row = await client.run_ws_command(
                {
                    "type": "config/entity_registry/get",
                    "entity_id": f"script.{storage_key}",
                },
                expected_error_codes=frozenset({"not_found", "invalid_format"}),
            )
        except HomeAssistantCommandError as refusal:
            # The list below answers for a renamed script; it raises its own
            # refusal when the registry cannot be read at all.
            logger.debug("No registry entry script.%s: %s", storage_key, refusal)
        else:
            entity_id = _matching_entity_id([row], storage_key, domain)
            if entity_id is not None:
                return entity_id
    try:
        rows = await client.run_ws_command({"type": "config/entity_registry/list"})
    except HomeAssistantCommandError as refusal:
        raise refusal.reworded(f"Entity registry lookup failed: {refusal}") from refusal
    return _matching_entity_id(rows, storage_key, domain)


async def resolve_entity_id_after_write(
    client: Any,
    storage_key: str,
    domain: str,
    *,
    timeout: float | None = None,
    poll_interval: float = 0.2,
) -> str | None:
    """Poll for the entity ID before post-write steps or a scene activation.

    An empty registry read can precede asynchronous registration even inside
    the component. Retry against one deadline, checking component availability
    on every attempt. A positive budget includes in-flight lookups and sleeps;
    zero requests one lookup without a time limit, for test fixtures. No entry
    within the budget returns None, also when the budget ends during a lookup
    or a sleep; no id is constructed, since ``<domain>.<key>`` can be another
    object's entity. A failed registry read raises; cancellation always
    propagates.

    Config reads, removals and script runs do not use this helper;
    ``post_write_entity`` skips it when a write requests no post-write step.
    The optional budget and interval support deterministic tests without
    extending production waits.
    """
    storage_key = storage_key.removeprefix(f"{domain}.")
    budget = RESOLVE_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + budget
    try:
        async with asyncio.timeout(budget if budget > 0 else None):
            while True:
                entity_id = await lookup_entity_id(client, storage_key, domain)
                if entity_id is not None:
                    return entity_id
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(poll_interval, remaining))
                if time.monotonic() >= deadline:
                    break
    except TimeoutError:
        # The timer cancels the lookup or sleep in flight at the deadline.
        pass
    logger.debug("Registry budget exhausted for %s.%s", domain, storage_key)
    return None


async def scene_entity_to_activate(client: Any, scene_id: str) -> str:
    """The entity a standalone activation of ``scene_id`` turns on.

    ``scene.<x>`` is taken as-is. A bare id is the registry entry of the scene
    with that id, wherever its YAML defines it. Without one, a key stored in
    ``scenes.yaml`` waits for its entry and activates nothing when none appears,
    never ``scene.<id>``, which can be another scene's; any other bare id
    becomes ``scene.<id>`` (an integration scene, or a YAML scene without an
    ``id``), and so does every bare id without an entry for a non-admin token,
    which Core does not let read ``scenes.yaml``. A failed registry or config
    read raises.
    """
    if scene_id.startswith("scene."):
        entity_id: str | None = scene_id
    else:
        entity_id = await lookup_entity_id(client, scene_id, "scene")
        if entity_id is None:
            try:
                stored = await client._config_exists("scene", scene_id)
            except HomeAssistantAdminRequiredError:
                stored = False
            if stored:
                entity_id = await resolve_entity_id_after_write(
                    client, scene_id, "scene"
                )
            else:
                entity_id = f"scene.{scene_id}"
    if entity_id is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.ENTITY_NOT_FOUND,
                f"The scene stored under key '{scene_id}' has no registered "
                "entity yet, so no scene was activated",
                suggestions=["Retry once Home Assistant has loaded the scene"],
                context={"scene_id": scene_id},
            )
        )
    return entity_id


async def activate_scene(
    client: Any, response: dict[str, Any], entity_id: str, *, standalone: bool
) -> None:
    """Turn the scene on; raise when standalone, warn after a config write.
    ``activated`` is None when the scene may or may not have run: the call got no
    answer, or the scene did not confirm it."""
    activated: bool | None = False
    try:
        warnings = await turn_on_scene(client, entity_id)
        activated = None if warnings else True
    except ToolError as exc:
        if standalone:
            raise
        reason = extract_structured_error_reason(exc) or str(exc)
        warnings = [_not_activated(reason)]
    except LOOKUP_ERRORS as exc:
        unanswered = isinstance(exc, HomeAssistantConnectionError) and not isinstance(
            exc, HomeAssistantCommandNotSent
        )
        if standalone:
            context = {"action": "activate", "entity_id": entity_id}
            if unanswered:
                raise_unanswered(
                    "scene.turn_on",
                    exc,
                    read=False,
                    context=context,
                    hint="ha_get_state shows when the scene last ran",
                )
            exception_to_structured_error(exc, context=context)
        logger.warning("Scene %s not activated after config write: %s", entity_id, exc)
        if unanswered:
            activated = None
            warnings = [
                later_write_warning("The scene was saved", "its activation", exc)
            ]
        else:
            warnings = [_not_activated(str(exc))]
    response["activated"] = activated
    if warnings:
        response.setdefault("warnings", []).extend(warnings)


def _not_activated(reason: str) -> str:
    return f"Scene config was written, but the scene could not be activated: {reason}"


async def post_write_entity(
    client: Any,
    storage_key: str,
    domain: str,
    result: dict[str, Any],
    *,
    wait: bool,
    category: str | None,
    activate: bool = False,
    caller_id: str | None = None,
) -> str | None:
    """Resolve the entity for the post-write steps (wait, category, activate).

    With none of them requested this returns None without a lookup. When no
    entity is found, a warning in ``result`` names the cause and the skipped
    steps, and a requested activation is reported as ``activated: False``.
    ``<domain>.<bare caller id>`` stands in, without a warning, only when the
    caller's id resolved to another storage key before the write: only the
    script write passes ``caller_id``, takes that key from the registry entry
    of ``script.<id>`` and refuses a bare id that names another key, so the
    registry named it as this script's entity.
    """
    steps = {"wait": wait, "category": category, "activate": activate}
    if not any(steps.values()):
        return None
    storage_key = storage_key.removeprefix(f"{domain}.")
    bare_id = (caller_id or storage_key).removeprefix(f"{domain}.")
    fallback = f"{domain}.{bare_id}" if bare_id != storage_key else None
    cause = f"the entity registry showed no entity for {domain} '{storage_key}' in time"
    try:
        # With a wait, the lookup also gets the state wait's budget on top of
        # its own; after a hit the state wait still runs its full budget.
        entity_id = await resolve_entity_id_after_write(
            client,
            storage_key,
            domain,
            timeout=RESOLVE_TIMEOUT + REGISTER_TIMEOUT if wait else None,
        )
    except LOOKUP_ERRORS as exc:
        logger.warning(
            "Post-write registry read for %s.%s failed: %r", domain, storage_key, exc
        )
        entity_id = None
        cause = (
            f"the entity registry read for {domain} '{storage_key}' failed ({exc!r})"
        )
    except ToolError as failed:
        # The component failed the read after Core saved the config: the write
        # stands and the steps that need the entity are skipped.
        entity_id = None
        cause = (
            f"the entity registry read for {domain} '{storage_key}' failed "
            f"({extract_tool_error_message(failed)})"
        )
    entity_id = entity_id or fallback
    if entity_id is None:
        result.setdefault("warnings", []).append(
            f"Saved, but {cause}, so these steps were skipped: "
            f"{', '.join(name for name, on in steps.items() if on)}; retry them later"
        )
        if activate:
            result["activated"] = False
    return entity_id
