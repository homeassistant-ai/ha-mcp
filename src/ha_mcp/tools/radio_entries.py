"""Config entries and option warnings shared by radio listing and system health."""

from __future__ import annotations

from typing import Any, NamedTuple

from ..redaction import redaction_enabled
from .component_config_entries import SCRUB_DEGRADED_WARNING, fetch_config_entries
from .integration_schema import (
    entry_count,
    options_withheld_warning,
    withhold_component_options,
)


class RadioEntries(NamedTuple):
    """The radio's config entries and any warnings about their options."""

    rows: list[dict[str, Any]]
    warnings: list[str]
    loaded: bool | None


async def radio_entries(
    client: Any, domain: str, *, first_enabled: bool = False
) -> RadioEntries | None:
    """Read the domain's entries through the component.

    Return None when no component answers, so the caller takes its own read.
    With redact_secrets on, option values are withheld in the returned rows.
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
        withheld = sum(withhold_component_options(row) for row in read.rows)
        if withheld:
            warnings.append(options_withheld_warning(entry_count(withheld)))
    return RadioEntries(read.rows, warnings, read.loaded)
