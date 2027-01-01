"""Whether a read built on Core's 2027.1 LLM tools has to return their data.

Remove this module, and the branches that ask it, once 2027.1 is released.
"""

from __future__ import annotations

from typing import Any

from .topology import component_surface_available


async def core_tools_expected(ha_client: Any) -> bool:
    """True when Core is 2027.1 or newer and the component that calls its tools
    is there: the read then has Core's data, and a warning in its place is a
    failure. Anywhere else the read names which of the two is missing."""
    year, month = (await ha_client.get_config())["version"].split(".")[:2]
    return (int(year), int(month)) >= (2027, 1) and component_surface_available()
