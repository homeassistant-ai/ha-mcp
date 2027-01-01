"""Helper backups: ``helper_<type>``, for a storage helper or a flow helper.

Which of the two a type is depends on the connected Home Assistant, so it is
read from there at each fetch and restore (``backup_storage_helpers``,
``backup_flow_helpers``). ``helper_config_subentry`` is a domain of its own
(``backup_subentries``).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from typing import Any

from ._vendor.fastmcp.exceptions import ToolError
from .backup_engine.base import BackupManagerBase
from .backup_engine.errors import BackupRestoreError
from .backup_engine.handlers import (
    DomainHandler,
    HandlerFamily,
)
from .backup_entity_ids import without_unrecorded_icon
from .backup_flow_helpers import (
    fetch_flow_helper,
    flow_entry_id,
    flow_helper_handler,
    flow_label,
    restore_flow_helper,
)
from .backup_helper_target import stored_live_target, stored_safety_target
from .backup_storage_helpers import fetch_storage_helper, restore_storage_helper
from .tools.component_helper_collections import (
    storage_helper_types,
    stored_collection_types,
)
from .tools.helper_flows import helper_flow_types


def _helper_type(domain: str) -> str:
    return domain.removeprefix("helper_")


def is_helper_domain(domain: str) -> bool:
    """A storage or flow helper, excluding the separate subentry handler."""
    return domain.startswith("helper_") and domain not in (
        "helper_",
        "helper_config_subentry",
    )


async def is_flow_helper_domain(client: Any, domain: str) -> bool:
    # Not storage_helper_types: a helper_zone snapshot, from when
    # ha_config_set_helper wrote zones, holds a stored item.
    if not is_helper_domain(domain):
        return False
    return _helper_type(domain) not in await stored_collection_types(client)


async def _fetch(client: Any, entity_id: str, domain: str) -> Any:
    """A helper's snapshot by its type's own fetch."""
    is_flow = await is_flow_helper_domain(client, domain)
    fetch = fetch_flow_helper if is_flow else fetch_storage_helper
    return await fetch(client, entity_id, _helper_type(domain))


async def _restore(client: Any, entity_id: str, config: Any, domain: str) -> Any:
    """A helper's restore by its type, for a caller that has not read it."""
    helper_type = _helper_type(domain)
    try:
        is_flow = await is_flow_helper_domain(client, domain)
    except ToolError as err:  # nothing is sent before the type is known
        try:
            cause = (json.loads(str(err)).get("error") or {}).get("message")
        except ValueError:
            cause = None
        raise BackupRestoreError(
            f"{flow_label(helper_type)} helper could not be checked; restore was "
            f"not attempted: {cause or err}"
        ) from err
    restore = restore_flow_helper if is_flow else restore_storage_helper
    return await restore(client, entity_id, config, helper_type)


async def _names_an_entity(client: Any, entity_id: str, domain: str) -> bool:
    """Whether a flow helper is named by an entity instead of its config entry."""
    return "." in entity_id and await is_flow_helper_domain(client, domain)


def _snapshot_identity(entity_id: str, config: Any, helper_type: str) -> str:
    # Local history survives a collection being unloaded. Stored items carry an
    # id, flows an entry_id.
    if isinstance(config, dict) and "id" in config and "entry_id" not in config:
        return entity_id
    return flow_entry_id(entity_id, config, helper_type)


@asynccontextmanager
async def _write_guard(
    manager: BackupManagerBase, client: Any, entity_id: str, domain: str
) -> AsyncIterator[None]:
    """A flow helper's config-entry guard, which its restore holds as well."""
    # An entity_id (a removal by entity) resolves through a path of its own.
    if (
        client is not None
        and "." not in entity_id
        and await is_flow_helper_domain(client, domain)
    ):
        async with manager.config_entry_write_guard(entity_id):
            yield
    else:
        yield


async def _for_snapshot(helper: DomainHandler, client: Any) -> DomainHandler:
    """The handler of the type the snapshot's helper has now. A storage type
    whose collection is not loaded is not a helper flow Core offers, so it
    stays a storage helper."""
    helper_type = _helper_type(helper.domain)
    if await is_flow_helper_domain(
        client, helper.domain
    ) and helper_type in await helper_flow_types(client):
        return flow_helper_handler(helper, helper_type)
    return replace(
        helper,
        restore=partial(restore_storage_helper, helper_type=helper_type),
    )


def _handler(domain: str) -> DomainHandler | None:
    if not is_helper_domain(domain):
        return None
    helper_type = _helper_type(domain)
    return DomainHandler(
        domain,
        partial(_fetch, domain=domain),
        partial(_restore, domain=domain),
        is_alias=partial(_names_an_entity, domain=domain),
        snapshot_identity=partial(_snapshot_identity, helper_type=helper_type),
        write_guard=partial(_write_guard, domain=domain),
        for_snapshot=_for_snapshot,
        safety_target=partial(stored_safety_target, helper_type),
        gone_label=lambda config: f"{helper_type} {config.get('id')}",
        live_target=partial(stored_live_target, helper_type),
        compare=without_unrecorded_icon,
    )


async def _domains(client: Any) -> list[str]:
    return [f"helper_{kind}" for kind in await storage_helper_types(client)]


FAMILY = HandlerFamily(_handler, _domains, placeholder="helper_<flow helper type>")
