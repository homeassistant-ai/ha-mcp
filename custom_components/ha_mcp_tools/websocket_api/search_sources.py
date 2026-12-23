"""The entities Home Assistant's own searches find for a text, and a group's members.

The installed frontend's quick bar search decides typos and order. Core's name
search adds what the frontend does not know: aliases, disabled entities, and
the devices, areas, floors and labels whose entities belong to the answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.components.search import ItemType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import llm
from homeassistant.helpers.target import (
    TargetSelection,
    async_extract_excluded_entity_ids,
    async_extract_referenced_entity_ids,
)
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util.json import json_loads

from .. import card_definitions as cd
from .registry import _all_device_entries, _RegistryView

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State

    from ..frontend_build import FrontendBuild

_MARKERS = ('"ha-quick-bar"', "_getEntitiesMemoized", "_fuseIndexes")
_NAME = r"([\w$]+\.[\w$]+)"
# The quick bar's entity list, its search keys, its index and its search.
_LIST_RE = re.compile(
    r"_getEntitiesMemoized=\(0,[\w$]+\.[\w$]+\)\([\w$]+=>\(0," + _NAME + r"\)\("
)
_KEYS_RE = re.compile(
    r"_fuseIndexes=\{entity:\(0,[\w$]+\.[\w$]+\)\([\w$]+=>"
    r"this\._createFuseIndex\([\w$]+," + _NAME + r"\)"
)
_INDEX_RE = re.compile(
    r"_createFuseIndex=\([\w$]+,[\w$]+\)=>" + _NAME + r"\.createIndex"
)
_FIND_RE = re.compile(
    r"_filterGroup\([^)]*\)\{const [\w$]+=this\._fuseIndexes.*?return\(0,"
    + _NAME
    + r"\)\("
)

_MEMBERS_MARKERS = ("group_entities", "attributes.entity_id")
# The frontend's group rule: its registry entry's or its attributes' members.
_MEMBERS_RE = re.compile(
    r"([\w$]+)=\([\w$]+,[\w$]+\)=>\{const [\w$]+="
    r"[\w$]+\?\.capabilities\?\.group_entities"
)


def _expression(build: FrontendBuild) -> tuple[str, str]:
    """The quick bar's module and one expression that runs its entity search:
    ``(data, query)`` to the found entity IDs, best first."""
    module_id = build.module_containing(*_MARKERS)
    body = build.module_body(module_id) if module_id is not None else ""
    found = [r.search(body) for r in (_LIST_RE, _KEYS_RE, _INDEX_RE, _FIND_RE)]
    names = [match.group(1) for match in found if match]
    if module_id is None or len(names) != len(found):
        raise HomeAssistantError(
            "the installed frontend's quick bar search was not found"
        )
    entities, keys, fuse, find = names
    # Own names start with "__": the build's short ones differ per copy of a module.
    return module_id, (
        "(__data,__query)=>{const __localize=__key=>__data.titles[__key]||'';"
        f"const __items=(0,{entities})"
        "({...__data,localize:__localize,idPrefix:''});"
        f"return (0,{find})(__items,__query,__item=>__item.id,"
        f"{fuse}.createIndex({keys},__items)).map(__item=>__item.id)}}"
    )


def _run(build: FrontendBuild, data: dict[str, Any], query: str) -> list[str]:
    module_id, expr = _expression(build)
    found: list[str] = build.run_expression(module_id, expr, data, query)
    if any(entity_id not in data["states"] for entity_id in found):
        raise HomeAssistantError("its search returned something that is not an entity")
    return found


def _run_members(build: FrontendBuild, items: list[Any]) -> list[list[str] | None]:
    module_id = build.module_containing(*_MEMBERS_MARKERS)
    rule = _MEMBERS_RE.search(build.module_body(module_id)) if module_id else None
    if module_id is None or rule is None:
        raise HomeAssistantError(
            "the installed frontend's group member rule was not found"
        )
    members: list[list[str] | None] = build.run_expression(
        module_id,
        f"__items=>__items.map(__item=>{rule.group(1)}(__item[0],__item[1])??null)",
        items,
    )
    return members


def _state_json(states: Collection[State]) -> dict[str, Any]:
    """The states as the frontend gets them: Core's get_states leaves out one
    that has no JSON form."""
    sent: dict[str, Any] = {}
    for state in states:
        with contextlib.suppress(ValueError, TypeError):
            sent[state.entity_id] = json_loads(state.as_dict_json)
    return sent


async def _inputs(
    hass: HomeAssistant, view: _RegistryView, entity_ids: Collection[str]
) -> dict[str, Any]:
    """What Core sends the quick bar, for these entities."""
    states = [state for i in entity_ids if (state := hass.states.get(i))]
    entries = [entry for s in states if (entry := view.entity.async_get(s.entity_id))]
    language = hass.config.language
    return {
        "states": _state_json(states),
        "entities": {
            entry.entity_id: json_loads(entry.partial_json_repr)
            for entry in entries
            if entry.partial_json_repr is not None
        },
        "devices": {
            device.id: json_loads(device.json_repr)
            for device in _all_device_entries(view)
            if device.json_repr is not None
        },
        "areas": {
            area.id: {"area_id": area.id, "name": area.name, "floor_id": area.floor_id}
            for area in ar.async_get(hass).async_list_areas()
        },
        "floors": {
            floor.floor_id: {"floor_id": floor.floor_id, "name": floor.name}
            for floor in fr.async_get(hass).async_list_floors()
        },
        "language": language,
        "translationMetadata": {"translations": {}},
        "titles": await async_get_translations(
            hass, language, "title", {state.domain for state in states}
        ),
    }


async def _in_frontend[T](
    hass: HomeAssistant, deadline: float, run: Callable[..., T], *args: Any
) -> T:
    """``run`` with the installed frontend's code. Raises HomeAssistantError,
    TimeoutError or ValueError when it cannot; callers report a partial answer."""
    async with asyncio.timeout_at(deadline):
        build = await cd.async_get_definitions(hass, timeout=15)
        if build is None:
            raise HomeAssistantError(
                "the installed frontend's code is still loading; retry shortly"
                if cd.index_building()
                else "the installed frontend's code could not be loaded"
            )
        import quickjs  # installed at runtime, with the build

        try:
            return await hass.async_add_executor_job(run, build, *args)
        except (quickjs.JSException, RuntimeError) as err:
            raise HomeAssistantError(
                f"the installed frontend's code failed: {err}"
            ) from err


async def group_members(
    hass: HomeAssistant,
    view: _RegistryView,
    entity_ids: Collection[str],
    deadline: float,
) -> dict[str, list[str] | None]:
    """The members the frontend shows for each entity, None for no group."""
    states = _state_json([s for i in entity_ids if (s := hass.states.get(i))])
    items = [
        [
            states.get(entity_id, {"attributes": {}}),
            {
                "capabilities": getattr(
                    view.entity.async_get(entity_id), "capabilities", None
                )
            },
        ]
        for entity_id in entity_ids
    ]
    return dict(
        zip(
            entity_ids,
            await _in_frontend(hass, deadline, _run_members, items),
            strict=True,
        )
    )


def core_matches(
    hass: HomeAssistant, query: str, item_type: str, include_disabled: bool
) -> list[str]:
    """The IDs Core's ``search__search`` tool finds, in its order, by its own item
    list and rank; the tool itself gives five per call."""
    from homeassistant.components.search.llm import _ITEMS

    folded = query.casefold()
    ranked = [
        (rank, (name or "").casefold(), item_id)
        for item_id, name, names, aliases, other in _ITEMS[item_type](
            hass, include_disabled
        )
        if (rank := llm.rank_name_match(folded, names, aliases, other)) is not None
    ]
    return [item_id for _rank, _name, item_id in sorted(ranked)]


def _members(hass: HomeAssistant, matched: Mapping[str, list[str]]) -> set[str]:
    """The entities Core reaches from the devices, areas, floors and labels it
    found, as its target exclusion resolves them: hidden ones included. The
    disabled ones of a device, which it leaves out, are added."""
    target = {
        "device_id": matched[ItemType.DEVICE]
        + [
            device.id
            for label_id in matched[ItemType.LABEL]
            for device in dr.async_entries_for_label(dr.async_get(hass), label_id)
        ],
        "area_id": matched[ItemType.AREA],
        "floor_id": matched[ItemType.FLOOR],
        "label_id": matched[ItemType.LABEL],
    }
    # An area's devices count only for entities without an area of their own.
    direct, reached = (
        async_extract_referenced_entity_ids(
            hass, TargetSelection(config)
        ).referenced_devices
        for config in ({"device_id": target["device_id"]}, target)
    )
    return async_extract_excluded_entity_ids(
        hass, TargetSelection({"exclude": target})
    ) | {
        entry.entity_id
        for device_id in reached
        for entry in er.async_entries_for_device(er.async_get(hass), device_id, True)
        if entry.disabled_by and (device_id in direct or not entry.area_id)
    }


async def find_entities(
    hass: HomeAssistant,
    view: _RegistryView,
    query: str,
    entity_ids: Collection[str],
    include_disabled: bool,
    deadline: float,
) -> tuple[list[str], list[str]]:
    """Those of ``entity_ids`` the query finds, best first (all, in their order,
    without a query), and why the frontend's search is missing, if it is.

    An exact entity ID skips the frontend's search: it takes longest for one, and
    adds only entities with a similar ID.
    """
    if not query:
        return list(entity_ids), []
    found: list[str] = []
    reasons: list[str] = []
    if query not in entity_ids:
        try:
            data = await _inputs(hass, view, entity_ids)
            found = await _in_frontend(hass, deadline, _run, data, query)
        except (HomeAssistantError, TimeoutError, ValueError) as err:
            reasons.append(
                "Home Assistant's frontend search gave no result, so close "
                "spellings and words spread over name, device and area were not "
                f"matched: {str(err) or 'it took too long'}"
            )
    from homeassistant.components.search.llm import _ITEMS

    matched = {t: core_matches(hass, query, t, include_disabled) for t in _ITEMS}
    # In Core's order; the device, area, floor and label IDs drop out below.
    found += [item_id for ids in matched.values() for item_id in ids]
    found += sorted(_members(hass, matched))
    allowed = set(entity_ids)
    return [i for i in dict.fromkeys(found) if i in allowed], reasons
