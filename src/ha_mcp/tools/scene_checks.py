"""Refusals of the scene tools: the write checks return their problems,
``raise_problems`` reports all of a call's problems in one response, and the
``raise_*`` refusals refuse at once."""

from __future__ import annotations

import json
import logging
from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..errors import (
    ErrorCode,
    create_entity_not_found_error,
    create_entity_unavailable_after_dispatch_error,
    create_error_response,
)
from .component_advice import COMPONENT_INSTALL_HINT
from .component_api import ask_component, component_absent, core_tool_refusal
from .config_helpers.registry import validate_registry_ids
from .helpers import (
    exception_to_structured_error,
    raise_tool_error,
    tool_error_code,
    tool_error_from_response,
)
from .no_component import no_component_only
from .service_calls import ServiceCall, send_service_call, service_call_reply

logger = logging.getLogger(__name__)

# How long to wait for the scene's activation state once Core has answered. Most
# scenes write it before they apply; some (KNX) only once the device reports.
_SCENE_WRITE_S = 1.0


async def scene_body_problems(
    client: Any,
    config: dict[str, Any],
    storage_key: Any,
    action: str,
    *,
    captures: bool = False,
) -> list[dict[str, Any]]:
    """A config Core would not store as this scene under ``storage_key``;
    ``captures``: the write adds captured entities to it.

    Core writes the body over the entry at the URL key but keeps the body's
    ``id``, so a different id moves the scene to it: the registry entry under
    the old key is orphaned and the scene reloads as a new entity (#1168).
    Renaming is remove + create. ``id`` is optional and ``None`` means the
    same as leaving it out, but Core refuses ``None``, so it is dropped.

    Core's scene editor judges the body through the component (``scene_check``),
    so its refusal comes with the call's other problems, before anything is
    written.
    """
    if "id" in config and config["id"] is None:
        del config["id"]
    # What the write itself fills in: a missing name, and the captured states.
    filled: dict[str, Any] = {"name": "", **({"entities": {}} if captures else {})}
    verdict = await ask_component(client, "scene_check", config={**filled, **config})
    refusal = core_tool_refusal(verdict) if verdict else None
    problems = [refusal] if refusal else []
    if "id" in config and config["id"] != storage_key:
        problems.append(
            create_error_response(
                ErrorCode.VALIDATION_FAILED,
                f"config['id'] {config['id']!r} differs from the scene's storage "
                f"key {storage_key!r}; Core would store the scene under the new id",
                suggestions=[
                    f"Keep config['id'] as {storage_key!r}, or leave it out",
                    "To rename a scene, use ha_config_remove_scene + ha_config_set_scene",
                ],
                context={
                    "action": action,
                    "scene_id": storage_key,
                    "attempted_id": config["id"],
                },
            )
        )
    return problems


def raise_scene_id_refusal(
    identifier: str, storage_key: str, *, core: str = ""
) -> NoReturn:
    """``identifier`` is ``scene.<storage_key>``: no such entity is registered,
    while that storage key holds a scene. ``core`` is Core's refusal, which
    then leads the message."""
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_FAILED,
            f"{_lead(core)}{identifier} is no registered entity, while storage key "
            f"'{storage_key}' holds a scene; scene.<x> is read as an entity_id, "
            f"and the bare '{storage_key}' names the scene stored under that key",
            suggestions=[
                f"Pass '{storage_key}' for the scene stored under that key",
                "Pass the entity_id of the scene you mean; ha_search lists scenes",
                "To create a new scene, pass a storage key no scene uses",
            ],
            context={"scene_id": identifier, "storage_key": storage_key},
        )
    )


def entity_form_create_problems(
    scene_id: str, storage_key: str
) -> list[dict[str, Any]]:
    """A new scene asked for by entity_id. Core names the new entity after the
    scene's name, not after ``scene_id``, so the scene is created by storage key."""
    if scene_id == storage_key:
        return []
    return [
        create_error_response(
            ErrorCode.VALIDATION_FAILED,
            f"No scene {scene_id} exists; a new scene is created by storage key, "
            "and Core names its entity after the scene's name",
            suggestions=[
                f"Pass '{storage_key}' to create the scene under that storage key"
            ],
            context={"scene_id": scene_id, "storage_key": storage_key},
        )
    ]


async def category_problems(client: Any, category: str | None) -> list[dict[str, Any]]:
    """An unknown category, from ``category`` or ``config["category"]``: Core
    attaches any id unchecked, so it is refused before the upsert (#1168 R6/R8).
    A registry that cannot be read refuses the call at once (fail-closed)."""
    if not category:
        return []
    try:
        await validate_registry_ids(
            client, None, None, {"scene": category}, fail_closed=True
        )
    except ToolError as e:
        problem = json.loads(str(e))
        if problem["error"]["code"] != ErrorCode.VALIDATION_INVALID_PARAMETER:
            raise
        return [problem]
    return []


async def scene_input_problems(
    client: Any,
    config: dict[str, Any],
    storage_key: Any,
    action: str,
    category: str | None,
    *,
    captures: bool = False,
) -> list[dict[str, Any]]:
    """What refuses a scene write before it runs: its body and its category."""
    return [
        *await scene_body_problems(
            client, config, storage_key, action, captures=captures
        ),
        *await category_problems(client, category),
    ]


def prune_scene_metadata(config: dict[str, Any], storage_key: str | None) -> None:
    """Drop the ``metadata`` of entities a transform removed from ``entities``:
    Core would keep the orphans (#1168). Logged, so that a transform that drops
    an entity by mistake leaves a trace."""
    metadata, entities = config.get("metadata"), config.get("entities")
    # A missing or non-dict ``entities`` is left for Core to refuse.
    if not (isinstance(metadata, dict) and isinstance(entities, dict)):
        return
    if pruned := sorted(k for k in metadata if k not in entities):
        logger.info(
            f"python_transform pruned {len(pruned)} orphan "
            f"metadata key(s) from scene {storage_key}: {pruned}"
        )
    config["metadata"] = {k: v for k, v in metadata.items() if k in entities}


def raise_problems(problems: list[dict[str, Any]]) -> None:
    """Refuse the call when there are problems: the first one's response, which
    with several names them all and lists each under ``problems``."""
    if not problems:
        return
    first = problems[0]
    if len(problems) > 1:
        errors = [p["error"] for p in problems]
        suggestions = [
            s
            for e in errors
            for s in e.get("suggestions") or [e.get("suggestion")]
            if s
        ]
        listed = [
            {
                "code": p["error"]["code"],
                "message": p["error"]["message"],
                "context": {
                    k: v for k, v in p.items() if k not in ("success", "error")
                },
            }
            for p in problems
        ]
        error = {**errors[0], "suggestions": list(dict.fromkeys(suggestions))}
        error["message"] = "; ".join(e["message"] for e in errors)
        first = {**first, "error": error, "problems": listed}
    raise_tool_error(first)


def raise_bare_id_of_another_key(scene_id: str, storage_key: str) -> NoReturn:
    """No scene is stored under the bare ``scene_id``, while ``scene.<scene_id>``
    is the scene stored under ``storage_key``: the mirror of
    :func:`raise_scene_id_refusal`. A delete never falls back to that scene."""
    raise_tool_error(
        create_error_response(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"No scene is stored under key '{scene_id}', so nothing was deleted; "
            f"scene.{scene_id} is the scene stored under '{storage_key}'",
            suggestions=[f"Pass 'scene.{scene_id}' to delete that scene"],
            context={"scene_id": scene_id, "storage_key": storage_key},
        )
    )


def _lead(core: str) -> str:
    return f"{core.rstrip('.')}. " if core else ""


def leftover_step(entity_id: str) -> str:
    """The next step for a scene whose state Core only restored: a removed
    scene, or one whose integration or a running scene reload has yet to add it."""
    return (
        "Retry once its integration has loaded and a running scene reload has "
        "finished; if the scene was removed, remove its leftover entry with "
        f"ha_remove_entity(entity_id='{entity_id}')"
    )


async def _restored(client: Any, entity_id: str) -> bool:
    try:
        state = await client.get_entity_state(entity_id)
    except HomeAssistantAPIError, HomeAssistantAuthError, HomeAssistantConnectionError:
        return False  # it only picks the hint; the refusal stands
    return bool(state.get("attributes", {}).get("restored"))


async def turn_on_scene(client: Any, entity_id: str) -> list[str]:
    """Activate the scene with Core's own action tool and return its warnings.

    That tool renders a template, splits a list and answers success for a scene
    it does not have, while a tool policy judges the ``scene_id`` as written. So
    Core is asked for the state first: it has one only under a literal id."""
    step = (
        "If it is disabled, enable it with "
        f"ha_set_entity(entity_id='{entity_id}', enabled=True)"
    )
    try:
        await client.get_entity_state(entity_id)
    except HomeAssistantAPIError as refusal:
        find = [step, "Otherwise find the scene's entity_id with ha_search"]
        exception_to_structured_error(
            refusal,
            context={"action": "activate", "entity_id": entity_id},
            suggestions=find if refusal.status_code == 404 else None,
        )
    except HomeAssistantConnectionError as lost:
        raise HomeAssistantCommandNotSent(
            f"The scene's state could not be read, so it was not activated: {lost}"
        ) from lost
    call = ServiceCall("scene", "turn_on", entity_id=entity_id, confirm=True)
    seen = await send_service_call(client, call, timeout=_SCENE_WRITE_S)
    if seen is None:
        await refuse_unactivatable_scene(client, entity_id)
        await client.call_service("scene", "turn_on", {"entity_id": entity_id})
        return []
    try:
        service_call_reply(call, seen, lambda states, _targets: (states, []))
        if seen["not_applicable"]:  # only a restored state, no scene behind it
            raise_tool_error(create_entity_unavailable_after_dispatch_error(entity_id))
        if not seen["targets"]:  # a hidden scene, which the call left out
            raise_tool_error(create_entity_not_found_error(entity_id))
    except ToolError as refused:
        if tool_error_code(refused) == ErrorCode.ENTITY_UNAVAILABLE:
            raise await _with_next_step(client, entity_id, refused) from None
        raise
    if not seen["unconfirmed"]:
        return []
    warning = (
        f"Home Assistant took the activation, but {entity_id} reported no "
        f"activation within {_SCENE_WRITE_S:g} s; it may not have run"
    )
    return [warning]


async def _with_next_step(client: Any, entity_id: str, refused: ToolError) -> ToolError:
    """``refused`` with what to do about this unavailable scene first."""
    body = json.loads(str(refused))
    step = (
        leftover_step(entity_id)
        if await _restored(client, entity_id)
        else "Retry once the integration that provides the scene is available"
    )
    error = body["error"]
    error["suggestions"] = [step, *error["suggestions"]]
    error["suggestion"] = step
    return tool_error_from_response(body)


@no_component_only
def not_one_scene_warnings(config: dict[str, Any], storage_key: str) -> list[str]:
    """For a config Core stored although it is not one scene under
    ``storage_key``: with ``platform`` it is that platform's config. Core after
    2026.12 forbids the key (``components/scene/config.py``)."""
    if "platform" not in config:
        return []
    warning = (
        "Home Assistant stored this, but a config with 'platform' is not one scene: "
        f"the scene under key '{storage_key}' only loads if this is a list for the "
        "platform 'homeassistant' with a scene of that id in it. To store one scene, "
        "write its name and entities without 'platform'"
    )
    return [warning]


@no_component_only
async def refuse_unactivatable_scene(client: Any, entity_id: str) -> None:
    """Raise when HA's ``scene.turn_on``, a silent no-op on an unknown or
    unavailable entity, would skip ``entity_id``: ENTITY_NOT_FOUND without a
    state (also a disabled entity), ENTITY_UNAVAILABLE when unavailable. A
    failed state read raises as it is."""
    try:
        state = await client.get_entity_state(entity_id)
    except HomeAssistantAPIError as e:
        if e.status_code != 404:
            raise
        raise_tool_error(
            create_error_response(
                ErrorCode.ENTITY_NOT_FOUND,
                f"Scene {entity_id} not found in the state machine: it is missing, "
                "disabled or not loaded yet; Home Assistant skips such a scene, so "
                "nothing would be activated",
                context={"entity_id": entity_id},
                suggestions=[
                    (
                        "If it is disabled, enable it with "
                        f"ha_set_entity(entity_id='{entity_id}', enabled=True)"
                    ),
                    "Otherwise find the scene's entity_id with ha_search",
                ],
            )
        )
    if state.get("state") != "unavailable":
        return
    if state.get("attributes", {}).get("restored"):
        step = leftover_step(entity_id)
    else:
        step = "Retry once the integration that provides the scene is available"
    raise_tool_error(
        create_error_response(
            ErrorCode.ENTITY_UNAVAILABLE,
            f"Scene {entity_id} is unavailable; Home Assistant skips an "
            "unavailable scene, so nothing would be activated",
            context={"entity_id": entity_id},
            suggestions=[step],
        )
    )


async def raise_scene_not_storage_error(
    client: Any,
    scene_id: str,
    platform: str | None,
    *,
    remove: bool = False,
    core: str = "",
    disabled: bool = False,
    read: bool = False,
) -> NoReturn:
    """Raise ``CONFIG_NOT_FOUND`` for a scene that exists but has no editable config.

    The scene entity was confirmed to exist - in the entity registry, or, for an
    ``id``-less YAML scene that has no registry entry, in the state machine - but
    ``config/scene/config/{id}``, backed only by the managed ``scenes.yaml``, has
    no entry for it. That is the not-a-storage-scene case (a Hue/vendor scene, a
    scene defined directly in YAML, or one made by ``scene.create``): the entity
    EXISTS, so ``ENTITY_NOT_FOUND`` would be wrong (issue #1971). ``platform``
    names the owning integration when the registry exposed it. With ``remove``, a
    bare ``scene_id`` and no known integration, unless the scene's state is only
    restored, the first suggestion names the entity_id form, by which a
    ``scene.create`` scene is deleted. ``core`` is Core's refusal, which then
    leads the message. A ``disabled`` entry has no state and one whose state Core
    only restored (a removed scene, or one its integration has yet to
    load) no scene to activate, so neither gets an activation hint. ``read``: the
    call asked for the config, which the component can return.
    """
    entity_id = f"scene.{scene_id.removeprefix('scene.')}"
    leftover = not disabled and await _restored(client, entity_id)
    if disabled:
        status = "is disabled in the entity registry and"
        suggestions = [
            (
                f"Enable it with ha_set_entity(entity_id='{entity_id}', enabled=True), "
                "or, if its definition is gone, remove the leftover entry with "
                f"ha_remove_entity(entity_id='{entity_id}')."
            ),
        ]
    elif leftover:
        status = "has only a restored state and"
        suggestions = [leftover_step(entity_id)]
    else:
        status = "exists but"
        suggestions = [
            f"Activate it with ha_config_set_scene(scene_id='{entity_id}', activate=True).",
        ]
    platform_note = f" Its integration is '{platform}'." if platform else ""
    suggestions.append(
        "ha_config_get_scene / ha_config_set_scene only read and edit Home "
        "Assistant UI/storage scenes (Settings > Automations & Scenes > Scenes). "
        "Edit any other scene where it is defined: in its integration or that "
        "integration's app, or in YAML. One made by scene.create cannot be edited."
    )
    if read and component_absent(client):
        suggestions.append(
            "With the ha_mcp_tools component, ha_config_get_scene returns a YAML "
            f"or scene.create scene. {COMPONENT_INSTALL_HINT}"
        )
    # A scene.create scene has no registry entry, so no integration is known.
    if remove and not (
        platform or disabled or leftover or scene_id.startswith("scene.")
    ):
        suggestions.insert(
            0,
            f"Pass '{entity_id}' to delete it if scene.create made it; a bare "
            "id names a storage key only.",
        )
    raise_tool_error(
        create_error_response(
            ErrorCode.CONFIG_NOT_FOUND,
            f"{_lead(core)}Scene '{entity_id}' {status} has no editable Home Assistant "
            f"storage configuration.{platform_note}",
            suggestions=suggestions,
            context={"scene_id": scene_id, "platform": platform},
        )
    )
