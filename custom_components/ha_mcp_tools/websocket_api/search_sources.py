"""The entities a text finds, the Entities page's filters and a group's members.

A copy of the frontend's quick bar search (``quick_bar_search``) decides typos
and order. Core's name search adds what the quick bar does not know: aliases,
disabled entities, and the devices, areas, floors and labels whose entities
belong to the answer. A group's members are read from Core; only the Entities
page's filters run the frontend's code.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.search import ItemType
from homeassistant.const import ATTR_ENTITY_ID, ATTR_GROUP_ENTITIES
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.helpers.group import get_group_entities
from homeassistant.helpers.translation import async_get_translations

from .. import card_definitions as cd
from .. import quick_bar_search
from ..page_host import core_answers, shared_page
from ..search_locations import related
from ..search_page import SearchPage
from .registry import _device_entry, _RegistryView, _state_json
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


def _device_name(device: Any) -> str | None:
    return (device.name_by_user or device.name) if device else None


async def _search_items(
    hass: HomeAssistant, view: _RegistryView, entity_ids: Collection[str]
) -> list[tuple[str, tuple[str | None, ...]]]:
    """Each of these entities that has a state, with the texts the quick bar
    searches of it, in the order of ``quick_bar_search.WEIGHTS``. The entities
    come in Core's own order, which the quick bar leaves equal matches in."""
    wanted = set(entity_ids)
    states = [state for state in hass.states.async_all() if state.entity_id in wanted]
    titles = await async_get_translations(
        hass, hass.config.language, "title", {state.domain for state in states}
    )
    items: list[tuple[str, tuple[str | None, ...]]] = []
    for state in states:
        entry = view.entity.async_get(state.entity_id)
        device = _device_entry(view, entry.device_id) if entry else None
        above = isinstance(device, dr.ChildDeviceEntry) and _device_entry(
            view, device.parent_device_id
        )
        area_id = er.async_get_effective_area_id(hass, entry) if entry else None
        area = view.area.async_get_area(area_id) if area_id else None
        texts = (
            (entry.name or entry.original_name) if entry else state.name,
            state.name,
            _device_name(device),
            _device_name(above),
            area.name if area else None,
            titles.get(f"component.{state.domain}.title") or state.domain,
            state.entity_id,
        )
        items.append((state.entity_id, texts))
    return items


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


def group_members(
    hass: HomeAssistant, view: _RegistryView, entity_ids: Collection[str]
) -> dict[str, list[str] | None]:
    """The members Core lists for each entity, None for no group.

    Core's group helper holds the groups it has loaded. One it has unloaded,
    such as a group disabled since Home Assistant started, still has them in
    its registry entry. A group the helper does not hold lists them in its state
    under ``entity_id``, where Core's ``get_entity_ids`` reads them; a scene
    lists its entities there too.
    """
    loaded = get_group_entities(hass)
    found: dict[str, list[str] | None] = {}
    for entity_id in entity_ids:
        entity = loaded.get(entity_id)
        if entity is not None and entity.group is not None:
            found[entity_id] = list(entity.group.member_entity_ids)
            continue
        kept = getattr(view.entity.async_get(entity_id), "capabilities", None) or {}
        ids = kept.get(ATTR_GROUP_ENTITIES)
        if ids is None and (state := hass.states.get(entity_id)):
            ids = state.attributes.get(ATTR_ENTITY_ID)
        # Other entities keep a single value of their own under ``entity_id``.
        several = isinstance(ids, (list, tuple, set, frozenset))
        found[entity_id] = list(ids) if several else None
    return found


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
) -> list[str]:
    """Those of ``entity_ids`` the query finds, best first (all, in their order,
    without a query).

    An exact entity ID skips the quick bar's search, which would only add the
    entities with a similar ID.
    """
    if not query:
        return list(entity_ids)
    found: list[str] = []
    if entity_ids and query not in entity_ids:
        items = await _search_items(hass, view, entity_ids)
        found = await hass.async_add_executor_job(quick_bar_search.find, query, items)
    from homeassistant.components.search.llm import _ITEMS

    matched = {t: core_matches(hass, query, t, include_disabled) for t in _ITEMS}
    # In Core's order; the device, area, floor and label IDs drop out below.
    found += [item_id for ids in matched.values() for item_id in ids]
    found += sorted(await matched_entities(hass, matched))
    allowed = set(entity_ids)
    return [i for i in dict.fromkeys(found) if i in allowed]
