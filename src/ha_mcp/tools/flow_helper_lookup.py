"""Resolve the helper behind an entity_id for ha_remove_helpers_integrations."""

from typing import Any, Literal, NoReturn

from ..client.exceptions import HomeAssistantCommandError
from ..errors import ErrorCode, create_error_response
from .component_api import component_serves
from .component_helper_collections import (
    removal_call,
    storage_helper_types,
    stored_collection_types,
)
from .core_refusals import raise_core_refusal
from .helper_flows import helper_flow_types, listed_helper_flows
from .helpers import get_entity_state_or_none, raise_tool_error
from .no_component import no_component_only
from .zone_home import HOME_ZONE

YAML_HELPER_REMOVAL = (
    "YAML-configured helpers must be removed by editing the configuration file."
)
YAML_HELPER_SUGGESTION = "Edit the YAML file and reload the relevant integration."


def not_stored_reply(
    helper_type: str, unique_id: str, target: str
) -> tuple[ErrorCode, str, str]:
    """The error when Core holds no stored item to delete.

    Core's storage collection holds only UI-created items, so another helper
    is YAML-configured or already deleted. Tags have no YAML form, so a tag
    id with no stored item names no tag.
    """
    if helper_type == "tag":
        return (
            ErrorCode.ENTITY_NOT_FOUND,
            f"Home Assistant has no tag with the id '{unique_id}'.",
            "Find the tag's id or its entity_id (tag.<name>) with ha_search().",
        )
    return (
        ErrorCode.RESOURCE_NOT_FOUND,
        (
            f"Home Assistant has no stored {helper_type} '{unique_id}': {target} is "
            f"YAML-configured or was already deleted. {YAML_HELPER_REMOVAL}"
        ),
        YAML_HELPER_SUGGESTION,
    )


FlowLookupReason = Literal[
    "ok",
    "wrong_helper_type",
    "bare_id_not_supported",
    "not_in_registry",
    "not_registry_managed",
    "no_config_entry",
]


async def _read_registry_entry(
    client: Any, entity_id: str
) -> tuple[dict[str, Any] | None, FlowLookupReason]:
    """Read ``entity_id``'s entity-registry entry, or ``(None, reason)``.

    On Core's ``not_found`` the entity's state decides between
    ``not_registry_managed`` and ``not_in_registry``. Any other refusal, and a
    reply without an entry, raise a ToolError: neither proves the entity is
    absent. A registry read that got no answer (HomeAssistantConnectionError,
    whose ``__cause__`` is the rejection for a refused token), and any failure
    of the state read but a 404, propagate to the caller's except chain.
    """
    try:
        entry = await client.run_ws_command(
            {"type": "config/entity_registry/get", "entity_id": entity_id}
        )
    except HomeAssistantCommandError as refusal:
        # Core answers an unknown entity with not_found; any other failure (a
        # proxy block, a malformed request) is no evidence of absence.
        if refusal.code != "not_found":
            raise_core_refusal(
                f"Reading the entity registry for {entity_id} failed",
                refusal,
                {"entity_id": entity_id},
            )
        return None, await _absence_reason(client, entity_id)

    if not isinstance(entry, dict) or not entry:
        _raise_unexpected_registry_reply(entity_id, entry)
    return entry, "ok"


def _raise_unexpected_registry_reply(entity_id: str, reply: Any) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            (
                f"Reading the entity registry for {entity_id} returned no "
                f"entry ({type(reply).__name__}). Nothing was changed."
            ),
            context={"entity_id": entity_id},
        )
    )


async def _absence_reason(client: Any, entity_id: str) -> FlowLookupReason:
    """Tell an entity Core keeps no registry entry for from a missing one.

    Core registers only entities with a ``unique_id``; one without it (a YAML
    template sensor without unique_id, ``zone.home``) still has a state. A
    state read failing with a status other than 404 propagates.
    """
    state = await get_entity_state_or_none(client, entity_id)
    return "not_registry_managed" if state else "not_in_registry"


def raise_unregistered_entity_error(
    target: str, helper_type: str | None, entity_id: str, hint: list[str] | None = None
) -> NoReturn:
    """Refuse an entity that has a state but no entity-registry entry."""
    raise_tool_error(
        create_error_response(
            ErrorCode.RESOURCE_NOT_FOUND,
            (
                f"{entity_id} has a state but no entity registry entry, so it "
                "is not managed through the registry and cannot be changed or "
                "removed here. Nothing was changed."
            ),
            context={
                "target": target,
                "helper_type": helper_type,
                "entity_id": entity_id,
            },
            suggestions=[
                *(hint or []),
                (
                    "Change or remove it where it is defined, e.g. in its YAML "
                    "file, and reload that integration."
                ),
                *(
                    [f"ha_set_zone(zone_id='{HOME_ZONE}') with new values edits it."]
                    if entity_id == HOME_ZONE
                    else []
                ),
            ],
        )
    )


async def get_entry_id_for_flow_helper(
    client: Any,
    helper_type: str,
    target: str,
) -> tuple[str | None, FlowLookupReason]:
    """Resolve a flow-helper target to its config_entry_id via entity_registry.

    Used by ha_remove_helpers_integrations when target is an entity_id
    (contains a '.') and helper_type is a known flow-helper type.

    Args:
        client: HomeAssistantClient instance.
        helper_type: Flow-helper type (one of Core's helper flows).
        target: Full entity_id, e.g. "sensor.my_meter". Bare IDs not
            supported for flow helpers (caller must provide entity_id).

    Returns:
        Tuple of (config_entry_id, reason). On success: (entry_id, "ok").
        On failure: (None, reason) where reason discriminates the cause so
        the caller can produce an accurate error response without an extra
        WebSocket round-trip.

    Raises:
        ToolError: the entity belongs to another integration than
            helper_type, or the registry read failed for a reason other than
            ``not_found``.
        HomeAssistantConnectionError, HomeAssistantAuthError: propagated.
        HomeAssistantAPIError: the state read that tells an unregistered
            entity from a missing one failed with a status other than 404.
    """
    flow_types = await helper_flow_types(client)
    if helper_type not in flow_types:
        return None, "wrong_helper_type"

    if "." not in target:
        return None, "bare_id_not_supported"

    entry, reason = await _read_registry_entry(client, target)
    if entry is None:
        return None, reason

    platform = entry.get("platform")
    config_entry_id = entry.get("config_entry_id")
    if not await component_serves(client):
        await _require_platform(client, target, helper_type, platform)
    elif config_entry_id or platform != helper_type:
        # An entity without an entry is asked for by its own id, which no entry has.
        named = f"{helper_type}:{config_entry_id or target}"
        await _require_entry(client, target, helper_type, platform, named)
    if not config_entry_id:
        return None, "no_config_entry"
    return config_entry_id, "ok"


async def _require_entry(
    client: Any, target: str, helper_type: str, platform: Any, named: str
) -> None:
    """Have Core look the entry up as ``named``, ``<helper_type>:<id>``. Its "not
    found" carries the integration the entity belongs to beside it."""
    try:
        await client.run_ws_command(
            {"type": "ha_mcp_tools/config_entry_lookup", "entry_id": named}
        )
    except HomeAssistantCommandError as refusal:
        hint = (
            f"{target} belongs to the '{platform}' integration. Nothing was changed. "
            "Pass that as helper_type if it is a helper."
        )
        raise_core_refusal(
            f"Finding the {helper_type} helper of {target} failed",
            refusal,
            {"target": target, "helper_type": helper_type, "platform": platform},
            [hint],
            code=ErrorCode.RESOURCE_NOT_FOUND,
        )


@no_component_only
async def _require_platform(
    client: Any, target: str, helper_type: str, platform: Any
) -> None:
    # A helper's entities are registered under its own integration, so a
    # foreign platform means the config_entry_id belongs to another integration.
    if platform != helper_type:
        _raise_platform_mismatch(
            target,
            helper_type,
            platform,
            await helper_flow_types(client) | await storage_helper_types(client),
        )


def _raise_platform_mismatch(
    target: str, helper_type: str, platform: Any, helper_types: frozenset[str]
) -> NoReturn:
    """Refuse an explicit flow-helper type that the entity's registry
    platform contradicts, naming the platform so the caller can tell whether
    omitting helper_type can work."""
    if platform in helper_types:
        retry = f"Pass helper_type='{platform}', or omit helper_type."
    else:
        retry = (
            f"Omit helper_type only if '{platform}' is a helper integration; "
            "otherwise use ha_remove_entity() to remove just this entity, or "
            "pass the integration's config entry_id as target."
        )
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            (
                f"{target} is not a {helper_type} helper: it belongs to the "
                f"'{platform}' integration. Nothing was changed."
            ),
            context={
                "target": target,
                "helper_type": helper_type,
                "platform": platform,
            },
            suggestions=[retry],
        )
    )


async def flow_helper_entry_id(
    client: Any, helper_type: str, helper_id: str, *, entry_ids: bool = True
) -> str:
    """The config entry a flow helper's ``helper_id`` names: its entry_id as
    given, or the entity_id of one of its entities, resolved as
    ha_remove_helpers_integrations resolves it. Without ``entry_ids`` a bare id
    is refused (removal checks no entry's domain). For a helper configured in
    YAML the lookup's answer carries ha_config_list_helpers' hint."""
    if entry_ids and "." not in helper_id:
        return helper_id
    entry_id, reason = await get_entry_id_for_flow_helper(
        client, helper_type, helper_id
    )
    if entry_id is None:
        from .config_helpers.listing import yaml_helper_hint  # import cycle

        hint = await yaml_helper_hint(client, helper_id)
        raise_flow_helper_lookup_error(reason, helper_type, helper_id, hint)
    return entry_id


def raise_flow_helper_lookup_error(
    reason: FlowLookupReason,
    helper_type: str | None,
    target: str,
    hint: list[str] | None = None,
) -> NoReturn:
    """Raise the structured error for a failed flow-helper entry_id lookup.

    ``reason`` discriminates the failure mode without a second WebSocket
    round-trip. The lookup helper already queried the registry; the response
    told us everything we need.
    """
    entity_id = target if "." in target else f"{helper_type}.{target}"
    hint = hint or []
    if reason == "not_registry_managed":
        raise_unregistered_entity_error(target, helper_type, entity_id, hint)
    if reason == "no_config_entry":
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_NOT_FOUND,
                (
                    f"Helper {target} is not a storage-based helper "
                    f"(no config entry). {YAML_HELPER_REMOVAL}"
                ),
                context={
                    "target": target,
                    "helper_type": helper_type,
                    "entity_id": entity_id,
                },
                suggestions=[*hint, YAML_HELPER_SUGGESTION],
            )
        )
    # wrong_helper_type cannot occur here because the dispatcher
    # already checked the storage types and Core's helper flows; the
    # assertion enforces that contract at runtime.
    assert reason != "wrong_helper_type"
    if reason == "not_in_registry":
        # Target is absent from the entity registry and has no
        # state. Surface as ENTITY_NOT_FOUND (entity-shaped target) so the
        # caller learns the identifier is unusable — the typo
        # case is the failure mode "absent → success" would
        # silently mask. Matches the bare_id_not_supported
        # branch below and sibling ha_remove_entity.
        raise_tool_error(
            create_error_response(
                ErrorCode.ENTITY_NOT_FOUND,
                (
                    f"Helper {target} not found in entity "
                    f"registry (looked up as {entity_id}). "
                    "It may have been removed or never "
                    "existed, or the identifier is a "
                    "typo. Verify with ha_search() "
                    "before retrying."
                ),
                context={
                    "target": target,
                    "helper_type": helper_type,
                    "entity_id": entity_id,
                },
                suggestions=[
                    "Use ha_search() — flow helper "
                    "types often expose entities under a "
                    "different domain than the helper_type "
                    "itself (e.g. utility_meter → sensor.*, "
                    "switch_as_x → switch.* / light.*)."
                    if helper_type
                    else "Find the entity_id with ha_search().",
                ],
            )
        )
    # bare_id_not_supported → caller passed a bare ID where an
    # entity_id was required. That's a call-shape error, not
    # missing-target; surface as ENTITY_NOT_FOUND with the
    # search suggestion so the caller can self-correct.
    raise_tool_error(
        create_error_response(
            ErrorCode.ENTITY_NOT_FOUND,
            (
                f"Helper {target} not found in entity registry "
                f"(looked up as {entity_id})."
            ),
            context={
                "target": target,
                "helper_type": helper_type,
                "entity_id": entity_id,
            },
            suggestions=[
                "For a config entry_id target, omit helper_type to delete it.",
                (
                    "Otherwise find the entity_id with ha_search(): flow "
                    "helpers often use another domain (utility_meter → sensor.*)."
                ),
            ],
        )
    )


async def resolve_helper_entity(client: Any, entity_id: str) -> tuple[str, str]:
    """Return the ``(helper_type, target)`` that removes the helper behind ``entity_id``.

    The registry ``platform`` names the integration that owns the entity: a
    storage helper or one of Core's helper flows (custom helper integrations
    included) is removed as that helper type; an entity of any other
    integration is refused.
    """
    entry, reason = await _read_registry_entry(client, entity_id)
    if entry is None:
        raise_flow_helper_lookup_error(reason, None, entity_id)
    platform = str(entry.get("platform"))
    if platform in await storage_helper_types(
        client
    ) or platform in await listed_helper_flows(client, platform):
        return platform, entity_id
    own_tool = platform in await stored_collection_types(client)
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            (
                f"{entity_id} belongs to the '{platform}' integration, which "
                "is not a helper. Nothing was changed."
            ),
            context={"target": entity_id, "platform": platform},
            suggestions=[f"To remove it, use {removal_call(platform, entity_id)}."]
            if own_tool
            else [
                "To remove only this entity, use ha_remove_entity().",
                (
                    "To delete the integration's config entry, pass its "
                    "entry_id as target."
                ),
            ],
        )
    )
    return None  # py/mixed-returns: explicit terminal; error handlers above always raise (NoReturn), unreachable
