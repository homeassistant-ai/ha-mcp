"""What Home Assistant knows about an automation or script beyond its stored body.

``ha_config_get_automation`` and ``ha_config_get_script`` report the item's
entity registry row, the load failure Core recorded for it and the references
Core finds in it. The component's ``automation_config`` lookup answers all
three in process. Without it the registry row comes from
``config/entity_registry/get`` and the load failure from Core's
``{entity_id}_validation_*`` repair issue; Core serves no references over its
API, so the automation read carries Core's ``search/related`` answer in their
place, under its own key because it is the broader Related set the frontend
shows.
"""

from __future__ import annotations

from typing import Any

from ..client.rest_client import HomeAssistantError
from .config_write_helpers import fetch_registry_entry
from .util_helpers import search_related

REFERENCES_NEED_COMPONENT = (
    "references need the ha_mcp_tools component's automation_config lookup, "
    "which gave no usable answer (component absent, outdated or failing); "
    "related holds Core's broader Related set instead (also the devices, "
    "areas and integrations of what the automation uses)"
)
REFERENCES_OMITTED_WITHOUT_COMPONENT = (
    "references need the ha_mcp_tools component's automation_config lookup, "
    "which gave no usable answer (component absent, outdated or failing); "
    "references are omitted"
)


def references_not_loaded(domain: str, blueprint_only: bool = False) -> str:
    what = (
        "references hold only the blueprint"
        if blueprint_only
        else "references unavailable"
    )
    return (
        f"{what}: Home Assistant has not loaded this {domain} "
        "(disabled, or it failed to load)"
    )


async def registry_details(
    client: Any,
    lookup: dict[str, Any] | None,
    entity_id: str | None,
    warnings: list[str],
    *,
    domain: str = "automation",
    related_fallback: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """The item's registry row, Core's validation verdict and references.

    ``lookup`` is the component's reply, None when the component did not answer.
    Set ``related_fallback`` false when the caller does not also report Core's
    Related set, so the warning does not promise it.
    """
    if lookup is not None:
        references = lookup.get("references")
        blueprint_only = references is not None
        # An item without a registry row is one Core holds when it names a
        # blueprint; otherwise there is nothing to say about it here.
        if lookup.get("loaded") is False and (
            blueprint_only or lookup.get("found") is not False
        ):
            warnings.append(references_not_loaded(domain, blueprint_only))
        return lookup.get("entity"), lookup.get("validation"), references
    warnings.append(
        REFERENCES_NEED_COMPONENT
        if related_fallback
        else REFERENCES_OMITTED_WITHOUT_COMPONENT
    )
    if entity_id is None:
        return None, None, None
    entity = await fetch_registry_entry(client, entity_id, warnings)
    return entity, await repair_validation(client, entity_id, warnings, domain), None


async def core_related(
    client: Any, entity_id: str | None, warnings: list[str]
) -> dict[str, Any] | None:
    """Core's Related set for the automation, what its UI's Related panel shows."""
    if entity_id is None:
        warnings.append(
            "related unavailable: no automation entity was found for this config id"
        )
        return None
    return await search_related(client, "automation", entity_id, warnings)


async def repair_validation(
    client: Any, entity_id: str, warnings: list[str], domain: str
) -> dict[str, Any] | None:
    """Core's validation verdict from the repair issue it raises for a failed load."""
    try:
        result = await client.send_websocket_message({"type": "repairs/list_issues"})
    except HomeAssistantError as e:
        warnings.append(f"validation status unavailable: {e}")
        return None
    if not result.get("success"):
        reason = result.get("error") or "request failed"
        warnings.append(f"validation status unavailable: {reason}")
        return None
    prefix = f"{entity_id}_validation_"
    for issue in (result.get("result") or {}).get("issues") or []:
        issue_id = issue.get("issue_id")
        if (
            issue.get("domain") != domain
            or not isinstance(issue_id, str)
            or not issue_id.startswith(prefix)
        ):
            continue
        status = issue_id.removeprefix(prefix)
        # Another remainder belongs to an item whose entity_id extends this
        # one (automation.x_validation_failed_y).
        if status.startswith("failed_") and "_validation_" not in status:
            placeholders = issue.get("translation_placeholders") or {}
            return {"status": status, "error": placeholders.get("error")}
    return None
