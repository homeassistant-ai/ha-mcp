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

import voluptuous as vol
from homeassistant.components.search import ItemType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import llm
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util.json import json_loads

from .. import card_definitions as cd
from ..search_locations import related
from .registry import _all_device_entries, _RegistryView
from .search_filters import page_data

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State

    from ..card_definitions import CardDefinitions
    from ..frontend_build import FrontendBuild

_GROUP = "src/data/group.ts"
# The frontend's group rule: its registry entry's or its attributes' members.
_MEMBERS_RE = re.compile(
    r"([\w$]+)=\([\w$]+,[\w$]+\)=>\{const [\w$]+="
    r"[\w$]+\?\.capabilities\?\.group_entities"
)


def stopped(missing: str) -> str:
    """Why an answer is partial after the frontend's part was stopped."""
    return (
        f"Home Assistant's frontend code did not finish within search_timeout, so "
        f"{missing}. Raise search_timeout and reply_timeout, or narrow the search "
        "with a filter."
    )


def _run_members(build: FrontendBuild, items: list[Any]) -> list[list[str] | None]:
    module_id = build.module_at(_GROUP)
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
) -> tuple[dict[str, Any], dict[str, str]]:
    """What Core sends the quick bar, for these entities, and its domain titles."""
    states = [state for i in entity_ids if (state := hass.states.get(i))]
    entries = [entry for s in states if (entry := view.entity.async_get(s.entity_id))]
    language = hass.config.language
    titles = await async_get_translations(
        hass, language, "title", {state.domain for state in states}
    )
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
    }, titles


async def _in_frontend[T](
    hass: HomeAssistant, deadline: float, run: Callable[[CardDefinitions], T]
) -> T:
    """``run`` with the installed frontend's code; its error is the command's.
    Raises TimeoutError at ``deadline`` (``loop.time``, which is
    ``time.monotonic``)."""
    async with asyncio.timeout_at(deadline):
        build = await cd.async_frontend_build(hass)
        import quickjs  # installed at runtime, with the build

        try:
            return await hass.async_add_executor_job(run, build)
        except (quickjs.JSException, RuntimeError, ValueError) as err:
            raise HomeAssistantError(
                f"The installed frontend's code failed: {err}"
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
            await _in_frontend(
                hass, deadline, lambda build: _run_members(build, items)
            ),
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
    """The entities of the devices, areas, floors and labels Core found."""
    areas, devices = ar.async_get(hass), dr.async_get(hass)
    items = [
        (kind, item_id)
        for kind in (ItemType.DEVICE, ItemType.AREA, ItemType.FLOOR, ItemType.LABEL)
        for item_id in matched[kind]
    ]
    for label_id in matched[ItemType.LABEL]:
        # A label's own search also names the area above a labelled device.
        items += [
            (ItemType.AREA, area.id)
            for area in ar.async_entries_for_label(areas, label_id)
        ]
        items += [
            (ItemType.DEVICE, device.id)
            for device in dr.async_entries_for_label(devices, label_id)
        ]
    return related(hass, items).get(ItemType.ENTITY, set())


async def filter_entities(
    hass: HomeAssistant,
    view: _RegistryView,
    entity_ids: Collection[str],
    filters: Mapping[str, list[str]],
    deadline: float,
) -> list[str]:
    """Those of ``entity_ids`` that Settings > Entities shows with ``filters``."""
    states = [state for i in entity_ids if (state := hass.states.get(i))]
    data = page_data(hass, view, entity_ids, filters) | {"states": _state_json(states)}
    statuses, kept = await _in_frontend(
        hass,
        deadline,
        lambda build: build.search.use(
            deadline, lambda page: (page.statuses, page.filter(data, deadline))
        ),
    )
    vol.Schema(
        {vol.Optional("status_filter"): [vol.In(statuses)]}, extra=vol.ALLOW_EXTRA
    )(dict(filters))
    return kept


async def find_entities(
    hass: HomeAssistant,
    view: _RegistryView,
    query: str,
    entity_ids: Collection[str],
    include_disabled: bool,
    deadline: float,
) -> tuple[list[str], list[str]]:
    """Those of ``entity_ids`` the query finds, best first (all, in their order,
    without a query), and why close spellings are missing, if they are.

    An exact entity ID skips the frontend's search: it takes longest for one, and
    adds only entities with a similar ID.
    """
    if not query:
        return list(entity_ids), []
    found: list[str] = []
    reasons: list[str] = []
    if entity_ids and query not in entity_ids:
        data, titles = await _inputs(hass, view, entity_ids)
        try:
            found = await _in_frontend(
                hass,
                deadline,
                lambda build: build.search.use(
                    deadline, lambda page: page.find(data, titles, query, deadline)
                ),
            )
        except TimeoutError:
            reasons.append(
                stopped(
                    "close spellings and words spread over name, device and area "
                    "were not matched"
                )
            )
    from homeassistant.components.search.llm import _ITEMS

    matched = {t: core_matches(hass, query, t, include_disabled) for t in _ITEMS}
    # In Core's order; the device, area, floor and label IDs drop out below.
    found += [item_id for ids in matched.values() for item_id in ids]
    found += sorted(_members(hass, matched))
    allowed = set(entity_ids)
    return [i for i in dict.fromkeys(found) if i in allowed], reasons
