"""The ``dashboard_cards`` websocket command: the card type list, or one card
type's form, from ``card_definitions``."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.helpers import area_registry as ar

from . import card_definitions as cd
from .component_command import ComponentCommand
from .custom_cards import custom_load_status
from .websocket_api.registry import _resolve_registries
from .websocket_api.search import _search_hidden, _visibility_param_schema

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State
    from homeassistant.helpers.area_registry import AreaEntry


def _no_definitions() -> dict[str, Any]:
    """The first describe after a Core start builds the frontend index; on a
    slow board that outlasts the command wait (#2744), so answer a timeout to
    retry on instead of letting the transport time out."""
    task = cd._build_task
    loading = cd._definitions is None and task is not None and not task.done()
    error = "describe_timeout" if loading else "unavailable"
    return {"success": False, "error": error}


async def _frontend_error(hass: HomeAssistant, card_type: str) -> str | None:
    """What the frontend's own error card says of a card of this type, or what
    the card check says in its place (a resource that did not load, a page
    that did not answer); None when it says nothing."""
    config = {"views": [{"cards": [{"type": card_type}]}]}
    warnings = await cd.async_card_warnings(hass, config)
    for warning in warnings:
        _, shown, text = warning.partition(f"({card_type}): ")
        if shown:
            return text
    return "; ".join(warnings) or None


def _described(
    definitions: cd.CardDefinitions,
    card_type: str,
    shown: tuple[list[State], list[str]],
    areas: list[AreaEntry],
) -> dict[str, Any] | None:
    states, said = shown
    described = definitions.describe(
        card_type, cd.frontend_states(states), cd.frontend_areas(areas)
    )
    if described is None or not said:
        return described
    return {**described, "warnings": [*described.get("warnings", []), *said]}


def _shown_states(
    hass: HomeAssistant, msg: dict[str, Any]
) -> tuple[list[State], list[str]]:
    """The states a new card is made from, without the entities the server's
    visibility filter hides, and that filter's warnings."""
    states = hass.states.async_all()
    if not msg.get("visibility"):
        return states, []
    hidden, _known, warnings, _degraded = _search_hidden(
        hass, _resolve_registries(hass), msg["visibility"]
    )
    return [state for state in states if state.entity_id not in hidden], warnings


async def _describe(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    definitions = await cd.async_get_definitions(hass, timeout=cd.CARD_WORK_SECONDS)
    if definitions is None:
        return _no_definitions()
    card_type = msg.get("card_type") or None
    custom = (
        await cd.async_get_custom_cards(hass, timeout=cd.CUSTOM_WAIT_SECONDS)
        if card_type is None or card_type.startswith("custom:")
        else None
    )
    builtin = await hass.async_add_executor_job(definitions.card_types)
    card_types = builtin + (custom.card_types() if custom else [])
    status = custom_load_status(custom)
    if card_type is None:
        return {
            "success": True,
            "card_types": card_types,
            "custom_status": status,
        }
    if card_type.startswith("custom:"):
        if status["state"] == "loading":
            raise TimeoutError
        describe = custom.describe if custom else lambda _tag: None
        described = await hass.async_add_executor_job(
            describe, card_type[len("custom:") :]
        )
    else:
        described = await hass.async_add_executor_job(
            _described,
            definitions,
            card_type,
            _shown_states(hass, msg),
            list(ar.async_get(hass).async_list_areas()),
        )
    if described is None:
        if card_type.startswith("custom:"):
            return {
                "success": False,
                "error": "custom_card_not_inspected",
                "error_text": await _frontend_error(hass, card_type),
                "custom_status": status,
            }
        return {
            "success": False,
            "error": "unknown_card_type",
            "error_text": await _frontend_error(hass, card_type),
            "card_types": [c["type"] for c in card_types],
        }
    return {"success": True, **described}


async def _dashboard_cards(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    try:
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            return await _describe(hass, msg)
    except TimeoutError:
        if cd._definitions is not None:  # the index is loaded; describe was slow
            return {"success": False, "error": "describe_timeout"}
        return _no_definitions()
    except ValueError as err:  # a card page the installed frontend does not fit
        return {"success": False, "error": str(err)}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="dashboard_cards",
        schema={
            vol.Optional("card_type"): str,
            vol.Optional("visibility"): _visibility_param_schema(),
        },
        handler=_dashboard_cards,
    ),
)
