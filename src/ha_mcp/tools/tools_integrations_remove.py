"""The tool that deletes helpers, config entries and config subentries."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Annotated, Any, NoReturn

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantCommandError,
)
from ..errors import ErrorCode, create_error_response
from .auto_backup import with_auto_backup
from .component_helper_collections import (
    storage_helper_types,
    stored_helper_target,
)
from .component_registry_lookup import resolve_entities_via_component
from .config_entry_backup import (
    flow_helper_backup_domain,
    removal_backup_domain,
    removal_backup_id,
    removal_helper_type,
    resolve_config_entry_backup_domain,
)
from .config_entry_flow import refuse_component_entry
from .config_helpers.listing import yaml_helper_hint
from .config_helpers.registry import _get_entities_for_config_entry
from .core_refusals import raise_core_refusal, refusal_code
from .flow_helper_lookup import (
    flow_helper_entry_id,
    not_stored_reply,
    raise_unregistered_entity_error,
    resolve_helper_entity,
)
from .helper_flows import require_helper_type
from .helpers import (
    exception_to_structured_error,
    get_entity_state_or_none,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
    validate_identifier_not_empty,
)
from .no_component import no_component_only
from .tool_hints import write_hints
from .ws_waiters import verify_entity_removed

logger = logging.getLogger(__name__)


# First wait between helper registry lookups; each later retry doubles it.
REGISTRY_RETRY_BASE_DELAY = 0.5


def _skip_removal_capture(kwargs: dict[str, Any]) -> bool:
    """Storage and flow deletions capture once the target is resolved."""
    helper_type = removal_helper_type(kwargs)
    if helper_type is None:
        return "." in str(kwargs.get("target", ""))
    return helper_type != "config_subentry"


@dataclass(frozen=True)
class _HelperRegistryRead:
    """What the entity registry says about a helper's entity."""

    unique_id: str | None = None
    # The registry holds an entry for it, with or without a unique_id.
    registered: bool = False
    # Core's refusal of the read, unless it was ``not_found``.
    refusal: HomeAssistantCommandError | None = None
    # One authoritative component lookup answered, not the retried Core read.
    via_component: bool = False


def _raise_registry_read_failure(
    target: str, entity_id: str, refusal: HomeAssistantCommandError
) -> NoReturn:
    """Report a failed registry read as itself: anything but Core's
    ``not_found`` proves nothing about whether the entity is registered."""
    raise_core_refusal(
        f"Reading the entity registry for {entity_id} failed",
        refusal,
        {"target": target, "entity_id": entity_id},
        ["Retry; check the Home Assistant connection if it keeps failing."],
        suffix=". Nothing was deleted.",
    )


class IntegrationRemovalTools:
    """Deletes helpers and integrations."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @tool(
        name="ha_remove_helpers_integrations",
        tags={"Helper Entities", "Integrations"},
        annotations=write_hints(
            "Remove Helper or Integration",
            destructive=True,
            idempotent=True,
            open_world=False,
        ),
    )
    @with_auto_backup(
        domain_fn=removal_backup_domain,
        id_fn=removal_backup_id,
        domain_resolver=resolve_config_entry_backup_domain,
        skip_fn=_skip_removal_capture,
    )
    @log_tool_usage
    async def ha_remove_helpers_integrations(
        self,
        target: Annotated[
            str,
            Field(
                description=(
                    "What to remove. One of: "
                    "(a) bare helper_id for SIMPLE helpers: the helper's "
                    "storage id, not the name of its entity, e.g. 'my_button'; "
                    "(b) full entity_id, "
                    "e.g. 'input_button.my_button' or 'sensor.my_meter'; "
                    "(c) config entry_id for any integration, with helper_type "
                    "omitted, e.g. value from ha_get_integration(); "
                    "(d) parent config entry_id for a config subentry."
                )
            ),
        ],
        helper_type: Annotated[
            str | None,
            Field(
                description=(
                    "A type from ha_config_list_helpers('all', catalog=True). "
                    "Omit to resolve the target automatically."
                ),
                default=None,
            ),
        ] = None,
        subentry_id: Annotated[
            str | None,
            Field(
                description=(
                    "Config subentry ID to remove; target is its parent entry_id."
                ),
                default=None,
            ),
        ] = None,
        confirm: Annotated[
            bool,
            Field(
                description="Must be True to confirm removal.",
                default=False,
            ),
        ] = False,
        wait: Annotated[
            bool,
            Field(
                description=(
                    "Wait for entity removal. Default: True. "
                    "Ignored for a direct config entry delete (an entry_id "
                    "target) or helper_type='config_subentry' (no entity "
                    "poll, require_restart returned)."
                ),
                default=True,
            ),
        ] = True,
    ) -> dict[str, Any]:
        """Remove a Home Assistant helper or integration config entry.

        Unifies three backend removal mechanisms — simple-helper websocket
        delete, config-entry delete, and config-subentry delete — behind one
        entry point; helper_type picks the path, or the entity registry does
        when an entity_id comes without one.

        WHEN NOT TO USE:
        - Only an entity, not its helper or config entry: `ha_remove_entity`.
        - A zone: `ha_remove_zone`.
        - YAML-configured helpers — they have no storage backend. Edit the
          YAML file and reload the relevant integration.
        - ha-mcp's own ha_mcp_tools entries are refused: manage them in the HA
          UI, or (server settings, developer mode on) with
          ha_dev_manage_mcp_server.

        ROUTING:
        - SIMPLE helper_type + storage id or entity_id removes the stored item.
        - FLOW helper_type (any helper flow Home Assistant lists: template, group,
          utility_meter, derivative, ...; custom helper integrations too)
          + full entity_id → resolve entity_id to
          config_entry_id via entity_registry, then delete the config entry. All
          sub-entities (e.g. utility_meter tariffs) are removed together. An
          entity registered by another integration is refused with
          VALIDATION_INVALID_PARAMETER and nothing is deleted.
        - subentry_id (helper_type omitted or "config_subentry") + parent
          entry_id → delete that one config subentry, whatever the target looks
          like. A subentry_id with any other helper_type is refused.
        - helper_type=None + entity_id → the entity's registry entry names its
          helper (storage type or helper flow); an entity of any other
          integration is refused with VALIDATION_INVALID_PARAMETER.
        - helper_type=None + entry_id → direct config entry delete.

        A target that cannot be removed raises a structured error rather than
        returning silent success: ENTITY_NOT_FOUND when the entity_id is absent
        from both the state machine and the entity registry, or for a bare
        helper_id no stored helper has (a bare helper_id on a FLOW target also
        raises it — FLOW resolution needs a full entity_id); RESOURCE_NOT_FOUND
        when it exists but is not storage- or registry-managed (a YAML-configured helper, or an entity with a state
        but no registry entry), for a config entry the backend reports as 404,
        or for a missing config subentry.
        Calling N times gives the same response. Transient connectivity failures
        raise their own codes (CONNECTION_FAILED, CONNECTION_TIMEOUT) so
        retry logic can branch separately.

        EXAMPLES:
        - Remove SIMPLE button: ha_remove_helpers_integrations(target="my_button", helper_type="input_button", confirm=True)
        - Remove FLOW utility_meter (any sub-entity works): ha_remove_helpers_integrations(target="sensor.energy_peak", helper_type="utility_meter", confirm=True)
        - Remove whatever helper owns an entity: ha_remove_helpers_integrations(target="sensor.energy_peak", confirm=True)
        - Remove any integration by entry_id: ha_remove_helpers_integrations(target="01HXYZ...", confirm=True)
        - Remove a config subentry: ha_remove_helpers_integrations(target="01HXYZ...", helper_type="config_subentry", subentry_id="subentry-123", confirm=True)

        WARNING: Removing a helper or integration that is referenced by
        automations, scripts, or other integrations may cause those to fail.
        Use ha_search() / ha_get_integration() to verify before removal.
        ha_manage_backup(scope="edits", action="restore") recreates removed FLOW
        helpers whose options could be snapshotted, and config subentries. It
        cannot recreate custom helper integrations (their options are withheld)
        or otp (no stored options); re-add those yourself, otp through the user
        in the HA UI.
        """
        # === Confirm gate (uniform for every path) ===
        if not confirm:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "Deletion not confirmed. Set confirm=True to proceed.",
                    context={
                        "target": target,
                        "helper_type": helper_type,
                        "warning": (
                            "This will delete the helper or integration. "
                            "Recovery is not guaranteed."
                        ),
                    },
                )
            )

        # === Empty/whitespace target gate (uniform for every path) ===
        # Empty/whitespace ``target`` would reach the destructive backend call
        # on every path: Path 1 (simple-helper websocket delete), Path 2
        # (flow-helper entity-resolution → entry_id delete), Path 3
        # (_delete_direct_entry → client.delete_config_entry("")), Path 4
        # (_delete_config_subentry → ws delete on empty parent entry_id).
        # Each path surfaces a different misleading error from HA. Reject
        # up-front so the caller learns the identifier was unusable before
        # any backend call.
        validate_identifier_not_empty(
            target,
            "target",
            suggestions=[
                "Use ha_get_integration() to find valid entry_ids",
                "For simple helpers, use ha_search() to find the helper_id",
                "For flow helpers, use ha_search() to find an entity_id",
            ],
            context={"helper_type": helper_type},
        )

        wait_bool = wait
        warnings: list[str] = []

        # === Routing dispatch: a subentry_id names a config subentry, nothing else ===
        helper_type = removal_helper_type(
            {"helper_type": helper_type, "subentry_id": subentry_id}
        )
        if helper_type is None and "." in target:
            # An entity_id alone: its registry entry names the helper, and the
            # resolved call runs the matching path with its own backup.
            helper_type, target = await self._resolve_helper_entity(target)

        if helper_type is None:
            # Path 3: Direct config entry delete (any integration)
            return await self._delete_direct_entry(target)

        if helper_type == "config_subentry":
            # Path 4: Delete one subentry under a parent config entry
            subentry_id = validate_identifier_not_empty(
                subentry_id,
                "subentry_id",
                suggestions=[
                    (
                        "Use ha_get_integration(entry_id=..., include_subentries=True) "
                        "to find subentry IDs"
                    ),
                ],
                context={"target": target, "helper_type": helper_type},
            )
            return await self._delete_config_subentry(target, subentry_id)

        if helper_type in await storage_helper_types(self._client):
            # Path 1: SIMPLE helper via websocket delete
            removed: dict[str, Any] = await self._delete_simple_helper(
                helper_type=helper_type, target=target, wait_bool=wait_bool
            )
            return removed

        # Path 2: FLOW helper via entity_id → config_entry_id lookup; a type
        # Home Assistant does not list as a helper flow is refused first.
        await require_helper_type(self._client, helper_type)
        return await self._delete_flow_helper(helper_type, target, wait_bool, warnings)

    async def _resolve_helper_entity(self, entity_id: str) -> tuple[str, str]:
        """Map an entity_id to the (helper_type, target) that removes its helper."""
        try:
            return await resolve_helper_entity(self._client, entity_id)
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            # Keep the classified suggestions (auth, connection) and add the
            # entry_id route, which does not resolve the entity in the registry.
            error = exception_to_structured_error(
                e, context={"target": entity_id}, raise_error=False
            )
            error["error"].setdefault("suggestions", []).append(
                "Or pass the helper's config entry_id as target "
                "(ha_get_integration() lists config entries)."
            )
            raise_tool_error(error)
            return None  # py/mixed-returns: explicit terminal; error handlers above always raise (NoReturn), unreachable

    # === Path 3: Direct config entry delete (any integration) ===
    async def _delete_direct_entry(self, entry_id: str) -> dict[str, Any]:
        """Delete a config entry directly via the REST delete API.

        Looks the entry up first and refuses ha-mcp's own ``ha_mcp_tools``
        entries before any DELETE is sent.
        """
        try:
            entry = await self._client.get_config_entry(entry_id)
            refuse_component_entry(
                entry.get("domain"),
                action="delete a config entry of",
                entry_id=entry_id,
            )
            result = await self._client.delete_config_entry(entry_id)
            require_restart = result.get("require_restart", False)
            return {
                "success": True,
                "action": "delete",
                "target": entry_id,
                "helper_type": "config_entry",
                "method": "config_entry_delete",
                "entry_id": entry_id,
                "entity_ids": [],
                "require_restart": require_restart,
            }
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            exception_to_structured_error(
                e,
                context={"entry_id": entry_id},
                suggestions=[
                    (
                        "Use ha_get_integration() without entry_id to "
                        "see all config entries"
                    ),
                ],
            )
        return None  # py/mixed-returns: explicit terminal; error handlers above always raise (NoReturn), unreachable

    # === Path 2: FLOW helper delete via entity_id → entry_id lookup ===
    async def _delete_flow_helper(
        self,
        helper_type: str,
        target: str,
        wait_bool: bool,
        warnings: list[str],
    ) -> dict[str, Any]:
        """Resolve target entity_id to config_entry_id, then delete entry.

        Multi-entity helpers (e.g. utility_meter with tariffs) are handled
        naturally — any sub-entity resolves to the same entry_id, and all
        sub-entities are waited for in parallel via asyncio.gather.
        """
        client = self._client
        try:
            # Step 1: resolve target → entry_id (typed reason on failure)
            entry_id = await flow_helper_entry_id(
                client, helper_type, target, entry_ids=False
            )

            result: dict[str, Any] = await self._delete_resolved_flow_helper(
                helper_type=helper_type,
                target=target,
                entry_id=entry_id,
                wait_bool=wait_bool,
                warnings=warnings,
            )
            return result

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            exception_to_structured_error(
                e,
                context={
                    "helper_type": helper_type,
                    "target": target,
                },
                suggestions=[
                    "Check Home Assistant connection",
                    "Verify the target exists using ha_search() "
                    + "or ha_get_integration()",
                ],
            )
            return None  # unreachable: exception_to_structured_error raises

    @with_auto_backup(
        domain_fn=flow_helper_backup_domain,
        id_fn=lambda kw: str(kw.get("entry_id") or ""),
    )
    async def _delete_resolved_flow_helper(
        self,
        *,
        helper_type: str,
        target: str,
        entry_id: str,
        wait_bool: bool,
        warnings: list[str],
    ) -> dict[str, Any]:
        """Remove a resolved flow entry, capturing Templates under their write lock."""
        client = self._client
        # Step 2: collect sub-entity IDs for the wait phase
        sub_entities = await _get_entities_for_config_entry(client, entry_id, warnings)
        entity_ids = [e["entity_id"] for e in sub_entities if "entity_id" in e]

        # Step 3: delete the config entry
        delete_result = await self._delete_flow_config_entry(
            entry_id, target, helper_type
        )

        require_restart = bool(
            isinstance(delete_result, dict)
            and delete_result.get("require_restart", False)
        )

        # Step 4: wait for all sub-entities to be removed in parallel
        response: dict[str, Any] = {
            "success": True,
            "action": "delete",
            "target": target,
            "helper_type": helper_type,
            "method": "config_flow_delete",
            "entry_id": entry_id,
            "entity_ids": entity_ids,
            "require_restart": require_restart,
            "message": (
                f"Successfully deleted {helper_type} (entry: {entry_id}, "
                f"{len(entity_ids)} sub-entities)."
            ),
        }
        if wait_bool and entity_ids:
            await asyncio.gather(
                *(verify_entity_removed(client, eid, response) for eid in entity_ids)
            )
        if warnings:
            response.setdefault("warnings", []).extend(warnings)
        return response

    async def _delete_flow_config_entry(
        self, entry_id: str, target: str, helper_type: str
    ) -> Any:
        """Delete the resolved config entry; Core's refusal raises. An entry gone
        since step 1 resolved it is Core's 404, not a success."""
        try:
            return await self._client.delete_config_entry(entry_id)
        except Exception as e:  # noqa: BLE001
            exception_to_structured_error(
                e,
                context={
                    "entry_id": entry_id,
                    "target": target,
                    "helper_type": helper_type,
                },
            )
        return None  # py/mixed-returns: explicit terminal; error handlers above always raise (NoReturn), unreachable

    async def _delete_config_subentry(
        self, entry_id: str, subentry_id: str
    ) -> dict[str, Any]:
        """Delete one config subentry under a parent config entry."""
        try:
            await self._client.delete_config_subentry(entry_id, subentry_id)
        except HomeAssistantCommandError as refusal:
            # A missing subentry is an error too: a silent success would mask
            # a typo in either id.
            listing = "ha_get_integration(entry_id=..., include_subentries=True)"
            raise_core_refusal(
                f"Failed to delete config subentry {subentry_id} of {entry_id}",
                refusal,
                {"entry_id": entry_id, "subentry_id": subentry_id},
                [f"List the entry's subentries with {listing}"]
                if refusal.code == "not_found"
                else None,
            )
        return {
            "success": True,
            "action": "delete",
            "target": entry_id,
            "helper_type": "config_subentry",
            "subentry_id": subentry_id,
            "method": "config_subentry_delete",
            "message": f"Successfully deleted config subentry: {subentry_id}",
        }

    # === Path 1: SIMPLE helper delete via websocket ===
    @with_auto_backup(domain_fn=removal_backup_domain, id_fn=removal_backup_id)
    async def _delete_simple_helper(
        self,
        *,
        helper_type: str,
        target: str,
        wait_bool: bool,
    ) -> dict[str, Any]:
        """Delete a SIMPLE helper via the websocket {type}/delete API.

        A bare id is a storage id (``stored_helper_target``), as
        ``ha_config_set_helper`` and the backups resolve it, and an entity_id
        goes by its registry entry: one read through the component, or the
        3-retry lookup without it. A target still unresolved is classified by
        why the registry has no usable record.
        """
        try:
            stored = await stored_helper_target(self._client, helper_type, target)
            if stored is not None:
                storage_id, entity, reason = stored
                response = await self._delete_simple_via_unique_id(
                    helper_type, storage_id, target, entity, wait_bool
                )
                if reason:
                    response.setdefault("warnings", []).append(reason)
                return response
            # stored_helper_target refuses a bare id no stored helper has.
            entity_id = target
            read = await self._resolve_helper_unique_id(entity_id)

            if not read.unique_id:
                return await self._delete_simple_helper_fallback(
                    helper_type, target, entity_id, read
                )

            return await self._delete_simple_via_unique_id(
                helper_type, read.unique_id, target, entity_id, wait_bool
            )

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            exception_to_structured_error(
                e,
                context={"helper_type": helper_type, "target": target},
                suggestions=[
                    "Check Home Assistant connection",
                    "Verify target exists using ha_search()",
                ],
            )
            return None  # unreachable: exception_to_structured_error raises

    async def _resolve_helper_unique_id(self, entity_id: str) -> _HelperRegistryRead:
        """Resolve a SIMPLE helper's unique_id from the entity registry. When the
        component answers, ONE in-process read replaces the
        3-attempt exponential-backoff loop. That loop absorbed the
        registry-registration LAG between a helper's creation and its entity
        landing in the registry index (not a WS-timing race — the legacy read
        hits the same live registry over the same socket); the single read is
        equally subject to that lag, but a bare id is resolved by its storage
        id before this read, and a stale/missing resolve is classified, never
        turned into a delete by a guessed id.
        Without the component, or with ``legacy_component_fallback`` on its error,
        the legacy retry loop runs.
        """
        client = self._client
        component = await resolve_entities_via_component(client, [entity_id])
        if component is not None:
            found = component.get("entities") or []
            unique_id = found[0].get("unique_id") if found else None
            if unique_id:
                logger.info(f"Found unique_id: {unique_id} for {entity_id}")
            return _HelperRegistryRead(unique_id, bool(found), via_component=True)
        return await self._resolve_unique_id_via_registry_retry(entity_id)

    @no_component_only
    async def _resolve_unique_id_via_registry_retry(
        self, entity_id: str
    ) -> _HelperRegistryRead:
        """Legacy 3-retry registry lookup for a helper's unique_id."""
        client = self._client
        read = _HelperRegistryRead()
        max_retries = 3
        for attempt in range(max_retries):
            logger.info(
                f"Getting entity registry for: {entity_id} "
                f"(attempt {attempt + 1}/{max_retries})"
            )

            # State check is informational only — disabled entities are
            # missing from the state machine but resolved via the registry
            # below (issue #1057). Kept as a debug breadcrumb rather than
            # removed; full removal is option 3.2 in #1057, deferred to a
            # separate PR for minimal blast radius here.
            try:
                state_check = await client.get_entity_state(entity_id)
                if not state_check:
                    logger.debug(
                        f"Entity {entity_id} not in state; "
                        "proceeding to registry lookup"
                    )
            except HomeAssistantAPIError as e:
                # State check is best-effort here; an APIError (e.g. 404)
                # is informational. Auth/connection errors must propagate
                # so they're not re-reported as ENTITY_NOT_FOUND below.
                logger.debug(f"State check failed for {entity_id}: {e}")

            # Registry lookup
            registry_msg: dict[str, Any] = {
                "type": "config/entity_registry/get",
                "entity_id": entity_id,
            }
            try:
                entry = await client.run_ws_command(registry_msg)
            except HomeAssistantCommandError as refusal:
                absent = refusal.code == "not_found"
                read = _HelperRegistryRead(refusal=None if absent else refusal)
            else:
                read = _HelperRegistryRead(entry.get("unique_id"), registered=True)
                if read.unique_id:
                    logger.info(f"Found unique_id: {read.unique_id} for {entity_id}")
                    break
            if attempt < max_retries - 1:
                wait_time = REGISTRY_RETRY_BASE_DELAY * (2**attempt)
                logger.debug(
                    f"No unique_id for {entity_id}, "
                    f"waiting {wait_time}s before retry..."
                )
                await asyncio.sleep(wait_time)
        return read

    async def _delete_simple_helper_fallback(
        self,
        helper_type: str,
        target: str,
        entity_id: str,
        read: _HelperRegistryRead,
    ) -> dict[str, Any]:
        """Classify a SIMPLE-helper target that names no stored helper.

        No stored id matched (``stored_helper_target``) and the registry
        lookup yielded no unique_id; deleting by the object id would guess a
        storage id that can belong to another helper's renamed entity. The
        target is absent from state and registry, or registered without a
        unique_id (ENTITY_NOT_FOUND); absent from state but still registered
        (SERVICE_CALL_FAILED); present but not registry-managed
        (RESOURCE_NOT_FOUND); or behind a failed registry read (its code).
        Always raises a structured error.
        """
        # Confirm via the registry too — a disabled entity is
        # state-absent but still registry-resident, so
        # state-absence alone is not enough to classify as
        # confirmed-absent. The APIError-404 branch routes the
        # never-existed-target case (HA returns 404 on
        # get_entity_state for unknown entity_ids) into the same
        # confirmed-absent path so the resulting ENTITY_NOT_FOUND
        # raise carries the structured "typo or removed" hint
        # message rather than a raw 404.
        if await self._state_absent(entity_id):
            if not await self._registry_still_has_entry(target, entity_id):
                logger.info(
                    f"Entity {entity_id} absent from state and "
                    "registry; surfacing as ENTITY_NOT_FOUND"
                )
                # Entity-shape target confirmed absent from both
                # the state machine and the entity registry.
                # Surface as ENTITY_NOT_FOUND — silent success
                # would mask the typo case (agent passed the
                # wrong helper_id / entity_id). Matches sibling
                # ha_remove_entity.
                raise_tool_error(
                    create_error_response(
                        ErrorCode.ENTITY_NOT_FOUND,
                        (
                            f"Helper {entity_id} not found. May indicate "
                            "it was already removed, never "
                            "existed, or the identifier is a "
                            "typo. Verify with "
                            "ha_search() before "
                            "retrying."
                        ),
                        context={
                            "target": target,
                            "helper_type": helper_type,
                            "entity_id": entity_id,
                        },
                    )
                )

            logger.warning(
                f"Entity {entity_id} absent from state but still "
                "in registry; treating as SERVICE_CALL_FAILED"
            )
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    (
                        f"Helper {target} could not be deleted: "
                        "its registry entry exists, but no "
                        "unique_id to delete it by was read from it."
                    ),
                    suggestions=[
                        "Re-enable the entity via "
                        + "ha_set_entity(enabled=True), then retry "
                        + "deletion.",
                        "Or inspect the entity registry entry "
                        + "directly to confirm unique_id presence.",
                    ],
                    context={
                        "target": target,
                        "entity_id": entity_id,
                    },
                )
            )

        if read.refusal is not None:
            # The state shows the entity exists; report the read failure.
            _raise_registry_read_failure(target, entity_id, read.refusal)
        # The state is present (an absent state raised above). If the
        # registry definitely has no entry — a component miss, or Core's
        # not_found — the entity is not registry-managed rather than missing.
        if not read.registered:
            raise_unregistered_entity_error(target, helper_type, entity_id)

        # The registry returned an entry, but without a unique_id. The
        # component path resolves via ONE authoritative in-process lookup (no
        # retry loop), so its text must not claim "3 attempts".
        if read.via_component:
            not_found_detail = (
                f"Component registry lookup found no unique_id for {entity_id}."
            )
        else:
            not_found_detail = (
                f"Registry entry for {entity_id} has no unique_id after 3 attempts."
            )
        raise_tool_error(
            create_error_response(
                ErrorCode.ENTITY_NOT_FOUND,
                not_found_detail,
                suggestions=[
                    (
                        "Helper may not be properly registered or was "
                        "already deleted. Use ha_search() to "
                        "verify."
                    ),
                ],
                context={"target": target, "entity_id": entity_id},
            )
        )
        return None  # py/mixed-returns: explicit terminal; error handlers above always raise (NoReturn), unreachable

    async def _state_absent(self, entity_id: str) -> bool:
        """Return True when ``entity_id`` is absent from the state machine.

        A non-404 APIError (transient/auth) is re-raised so it is not
        mis-classified as a missing target; a 404 is treated as state-absent.
        """
        return not await get_entity_state_or_none(self._client, entity_id)

    async def _registry_still_has_entry(self, target: str, entity_id: str) -> bool:
        """Return True if ``entity_id`` still has an entity-registry entry.

        Only Core's ``not_found``, or its ``invalid_format`` for an id that
        cannot name an entity, confirms absence. Any other failed read is
        raised as the read failure, so a disabled helper behind a blocked read
        is not reported as already removed.
        """
        try:
            await self._client.run_ws_command(
                {"type": "config/entity_registry/get", "entity_id": entity_id}
            )
        except HomeAssistantCommandError as refusal:
            if refusal.code in ("not_found", "invalid_format"):
                return False
            _raise_registry_read_failure(target, entity_id, refusal)
        return True

    async def _delete_simple_via_unique_id(
        self,
        helper_type: str,
        unique_id: str,
        target: str,
        entity_id: str | None,
        wait_bool: bool,
    ) -> dict[str, Any]:
        """Delete a SIMPLE helper by its storage id; ``entity_id`` is None when
        the helper has no entity in the registry."""
        client = self._client
        delete_message: dict[str, Any] = {
            "type": f"{helper_type}/delete",
            f"{helper_type}_id": unique_id,
        }
        logger.info(f"Sending WebSocket delete: {delete_message}")
        try:
            await client.run_ws_command(delete_message)
        except HomeAssistantCommandError as refusal:
            context = {
                "target": target,
                "entity_id": entity_id,
                "unique_id": unique_id,
            }
            # Core's storage collection holds only UI-created items; a YAML helper
            # has a registry entry with a unique_id but no stored item to delete.
            if refusal_code(refusal) is ErrorCode.RESOURCE_NOT_FOUND:
                hint = await yaml_helper_hint(client, entity_id) if entity_id else []
                code, message, suggestion = not_stored_reply(
                    helper_type, unique_id, target
                )
                raise_tool_error(
                    create_error_response(
                        code,
                        message,
                        context={**context, "ha_error_code": refusal.code},
                        suggestions=[*hint, suggestion],
                    )
                )
            raise_core_refusal(
                "Failed to delete helper",
                refusal,
                context,
                [
                    (
                        "Make sure the helper exists and is not being used "
                        "by automations or scripts"
                    ),
                ],
            )

        response: dict[str, Any] = {
            "success": True,
            "action": "delete",
            "target": target,
            "helper_type": helper_type,
            "method": "websocket_delete",
            "entry_id": None,
            "entity_ids": [entity_id] if entity_id else [],
            "require_restart": False,
            "unique_id": unique_id,
            "message": (
                f"Successfully deleted {helper_type}: {target} (entity: {entity_id})."
            ),
        }
        if wait_bool and entity_id:
            await verify_entity_removed(client, entity_id, response)
        return response


def register_integration_removal_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register the helper and integration removal tool."""
    register_tool_methods(mcp, IntegrationRemovalTools(client))
