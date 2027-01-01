"""The entities Home Assistant's own searches find for a text, and a group's members.

The installed frontend's quick bar search decides typos and order. Core's name
search adds what the frontend does not know: aliases, disabled entities, and
the devices, areas, floors and labels whose entities belong to the answer.
"""

from __future__ import annotations

import asyncio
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
from ..page_host import core_answers, shared_page
from ..search_locations import related
from ..search_page import SearchPage
from .registry import _all_device_entries, _RegistryView, _state_json
from .search_filters import page_filters

if TYPE_CHECKING:
    from homeassistant.core import Context, HomeAssistant

    from ..card_definitions import CardDefinitions


def stopped(missing: str) -> str:
    """Why an answer is partial after the frontend's part was stopped."""
    return (
        f"Home Assistant's frontend code did not finish within search_timeout, so "
        f"{missing}. Raise search_timeout and reply_timeout, or narrow the search "
        "with a filter."
    )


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
        **_page_config(hass),
    }, titles


def _page_config(hass: HomeAssistant) -> dict[str, Any]:
    return {"config": hass.config.as_dict(), "language": hass.config.language}


async def _in_frontend[T](
    hass: HomeAssistant, deadline: float, run: Callable[[CardDefinitions], T]
) -> T:
    """``run`` with the installed frontend's code; its error is the command's.
    Raises TimeoutError at ``deadline`` (``loop.time``, which is
    ``time.monotonic``), or after ``INDEX_WAIT_SECONDS`` while the index of
    the frontend is still being built."""
    build = await cd.async_frontend_build(
        hass, min(cd.INDEX_WAIT_SECONDS, deadline - hass.loop.time())
    )
    async with asyncio.timeout_at(deadline):
        import quickjs  # installed at runtime, with the build

        try:
            return await hass.async_add_executor_job(run, build)
        except (quickjs.JSException, RuntimeError, ValueError) as err:
            raise HomeAssistantError(str(err)) from err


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
                hass,
                deadline,
                lambda build: shared_page(build).use(
                    SearchPage, deadline, lambda page: page.members(items, deadline)
                ),
            ),
            strict=True,
        )
    )


def core_matches(
    hass: HomeAssistant, query: str, item_type: str, include_disabled: bool
) -> list[str]:
    """The IDs Core's ``search__search`` tool finds, in its order, by its own item
    list and rank. Not through the tool on purpose (#3451): it gives five per call,
    two hundred calls for a word that matches a thousand entities."""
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


async def matched_entities(
    hass: HomeAssistant, matched: Mapping[str, list[str]]
) -> set[str]:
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
    found: set[str] = set()
    for item in dict.fromkeys(items):
        found |= related(hass, [item]).get(ItemType.ENTITY, set())
        # Core's search reads every automation, too: a word that names hundreds
        # of devices would hold up Home Assistant.
        await asyncio.sleep(0)
    return found


async def filter_entities(
    hass: HomeAssistant,
    view: _RegistryView,
    entity_ids: Collection[str],
    filters: Mapping[str, list[str]],
    context: Context,
    deadline: float,
) -> list[str]:
    """Those of ``entity_ids`` that Settings > Entities shows with ``filters``."""
    shown = {
        "states": _state_json([s for i in entity_ids if (s := hass.states.get(i))]),
        **_page_config(hass),
    }
    chosen = page_filters(filters)
    answers = await core_answers(hass, context)
    try:
        statuses, listed = await _in_frontend(
            hass,
            deadline,
            lambda build: shared_page(build).use(
                SearchPage,
                deadline,
                lambda page: page.filter(shown, chosen, answers, deadline),
            ),
        )
    finally:
        answers.close()
    vol.Schema(
        {vol.Optional("status_filter"): [vol.In(statuses)]}, extra=vol.ALLOW_EXTRA
    )(dict(filters))
    # The page lists the whole registry.
    wanted = set(entity_ids)
    return [entity_id for entity_id in listed if entity_id in wanted]


async def find_entities(
    hass: HomeAssistant,
    view: _RegistryView,
    query: str,
    entity_ids: Collection[str],
    include_disabled: bool,
    context: Context,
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
        shown, titles = await _inputs(hass, view, entity_ids)
        answers = await core_answers(hass, context)
        try:
            found = await _in_frontend(
                hass,
                deadline,
                lambda build: shared_page(build).use(
                    SearchPage,
                    deadline,
                    lambda page: page.find(shown, titles, answers, query, deadline),
                ),
            )
        except TimeoutError:
            reasons.append(
                stopped(
                    "close spellings and words spread over name, device and area "
                    "were not matched"
                )
            )
        finally:
            answers.close()
    from homeassistant.components.search.llm import _ITEMS

    matched = {t: core_matches(hass, query, t, include_disabled) for t in _ITEMS}
    # In Core's order; the device, area, floor and label IDs drop out below.
    found += [item_id for ids in matched.values() for item_id in ids]
    found += sorted(await matched_entities(hass, matched))
    allowed = set(entity_ids)
    return [i for i in dict.fromkeys(found) if i in allowed], reasons
