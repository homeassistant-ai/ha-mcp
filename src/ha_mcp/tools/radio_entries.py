"""Config entries and option warnings shared by radio listing and system health."""

from __future__ import annotations

from typing import Any, NamedTuple

from ..redaction import redaction_enabled
from .component_config_entries import SCRUB_DEGRADED_WARNING, fetch_config_entries


class RadioEntries(NamedTuple):
    """The radio's config entries and any warnings about their options."""

    rows: list[dict[str, Any]]
    warnings: list[str]
    loaded: bool | None


async def radio_entries(
    client: Any, domain: str, *, first_enabled: bool = False
) -> RadioEntries | None:
    """Share the component's Core entry read across radio listing and health.

    Without a component each caller keeps its original WebSocket read.
    """
    read = await fetch_config_entries(
        client, domain=domain, first_enabled=first_enabled
    )
    if read is None:
        return None

    warnings = []
    if read.secret_scrub_degraded and read.rows:
        warnings.append(SCRUB_DEGRADED_WARNING)
    if redaction_enabled():
        from .integration_schema import (
            entry_count,
            options_withheld_warning,
            withhold_component_options,
        )

        withheld = sum(withhold_component_options(row) for row in read.rows)
        if withheld:
            warnings.append(options_withheld_warning(entry_count(withheld)))
    return RadioEntries(read.rows, warnings, read.loaded)
