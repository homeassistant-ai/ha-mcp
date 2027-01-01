"""Paging through a minimal ``get_system_overview``, on real Core.

Minimal shows a sample of a large domain. ``limit`` and ``offset`` cut pages
from that sample, one call per page, so every call has to draw the same one.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.smart_search import SmartSearchTools


async def test_minimal_pages_neither_repeat_nor_skip_entities(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    assert await async_setup_component(hass, "config", {})
    # One more than the sample holds: two draws rarely agree.
    for number in range(11):
        hass.states.async_set(f"sensor.probe_{number}", str(number))
    smart = SmartSearchTools(client=core_client)

    shown: list[str] = []
    offset: int | None = 0
    while offset is not None:
        page = await smart.get_system_overview(
            detail_level="minimal",
            include_entity_id=True,
            domains_filter=["sensor"],
            limit=1,
            offset=offset,
        )
        shown += [
            row["entity_id"] for row in page["domain_stats"]["sensor"]["entities"]
        ]
        offset = page["pagination"]["next_offset"]

    assert len(shown) == page["pagination"]["total_entity_results"]
    assert len(set(shown)) == len(shown)
