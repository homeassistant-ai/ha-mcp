"""A negative cap or offset is refused, and a cap of zero is not.

Each of these values ends up as a slice bound or a sample size. As a bound, -1
drops rows from the answer and the call still succeeds; as the sample size of
the default overview, it fails with ``Sample larger than population or is
negative``, which does not name the parameter.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp.exceptions import ValidationError
from ha_mcp._vendor.fastmcp.tools import Tool
from ha_mcp.client.rest_client import HomeAssistantClient

from ._registered_tools import all_registered_tools
from ._search_tool import search_tools_on


@pytest.mark.parametrize(
    ("tool", "parameter", "arguments"),
    [
        (
            "ha_config_get_calendar_events",
            "max_results",
            {"entity_id": "calendar.family"},
        ),
        ("ha_get_overview", "max_entities_per_domain", {}),
        ("ha_manage_app", "limit", {"slug": "a0d7b954_nodered", "path": "/flows"}),
        ("ha_manage_app", "offset", {"slug": "a0d7b954_nodered", "path": "/flows"}),
        ("ha_search", "per_domain_limit", {"query": "x", "group_by_domain": True}),
    ],
)
def test_a_negative_value_is_refused(
    tool: str, parameter: str, arguments: dict[str, Any]
) -> None:
    registered = all_registered_tools()[tool]

    with pytest.raises(
        ValidationError,
        match=rf"{parameter}\s+Input should be greater than or equal to 0",
    ):
        asyncio.run(registered.run({**arguments, parameter: -1}))


async def test_the_overview_takes_a_cap_of_zero_as_no_limit(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twelve lights, two more than the overview lists by default."""
    for i in range(12):
        hass.states.async_set(f"light.l{i}", "on")
    overview = Tool.from_function(
        search_tools_on(core_client, tmp_path, monkeypatch).ha_get_overview
    )

    result = await overview.run({"max_entities_per_domain": 0})

    assert result.structured_content is not None
    assert len(result.structured_content["domain_stats"]["light"]["entities"]) == 12
