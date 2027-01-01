"""A negative result cap is refused.

These caps end up as a slice end, and ``rows[:-1]`` answers with every row but
the last one, without a word about the missing row.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ha_mcp._vendor.fastmcp.exceptions import ValidationError

from ._registered_tools import all_registered_tools


@pytest.mark.parametrize(
    ("tool", "cap", "arguments"),
    [
        (
            "ha_config_get_calendar_events",
            "max_results",
            {"entity_id": "calendar.family"},
        ),
        ("ha_get_overview", "max_entities_per_domain", {}),
        ("ha_search", "per_domain_limit", {"query": "x", "group_by_domain": True}),
    ],
)
def test_a_negative_cap_is_refused(
    tool: str, cap: str, arguments: dict[str, Any]
) -> None:
    registered = all_registered_tools()[tool]

    with pytest.raises(ValidationError, match=cap):
        asyncio.run(registered.run({**arguments, cap: -1}))
