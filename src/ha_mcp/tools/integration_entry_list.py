"""The configured-entries list of ``ha_get_integration``.

The component read (one in-process read, options on each row) or Core's REST
entry list, summarised by state and paginated the same way on both paths.
"""

from __future__ import annotations

from typing import Any

from ..errors import ErrorCode, create_error_response
from .component_config_entries import SCRUB_DEGRADED_WARNING, fetch_config_entries
from .helpers import raise_tool_error, validate_identifier_not_empty
from .integration_schema import (
    entry_count,
    options_unread_warning,
    redact_component_options,
)
from .no_component import no_component_only
from .response_helpers import build_pagination_metadata
from .util_helpers import add_log_level, get_logger_levels


async def list_entries(
    client: Any,
    domain: str | None,
    include_opts: bool,
    limit_int: int,
    offset_int: int,
    integration_type: str | None = None,
) -> dict[str, Any]:
    """List config entries with optional domain and type filters and pagination."""
    # The component's one in-process read (domain and type filtered there,
    # options on each row).
    # Normalize the domain to HA's canonical lowercase: both the component
    # and Core's REST list filter by exact match.
    domain_norm = domain.strip().lower() if domain else None
    params: dict[str, str] = {}
    if domain_norm:
        params["domain"] = domain_norm
    if integration_type is not None:
        # A blank type matches no integration, so the list would come back
        # empty but for entries whose integration Core cannot find.
        params["type"] = validate_identifier_not_empty(
            integration_type, "integration_type"
        )
    read = await fetch_config_entries(
        client, domain=domain_norm, integration_type=params.get("type")
    )
    if read is not None:
        listed = await _list_entries_from_component(
            client,
            read.rows,
            domain_norm,
            include_opts,
            limit_int,
            offset_int,
        )
        if include_opts and read.secret_scrub_degraded:
            listed.setdefault("warnings", []).append(SCRUB_DEGRADED_WARNING)
        return listed
    return await _list_entries_from_core(
        client,
        params,
        domain_norm,
        include_opts,
        limit_int,
        offset_int,
    )


@no_component_only
async def _list_entries_from_core(
    client: Any,
    params: dict[str, str],
    domain_norm: str | None,
    include_opts: bool,
    limit_int: int,
    offset_int: int,
) -> dict[str, Any]:
    """Core's REST entry list, without options."""
    response = await _fetch_rest_entries(client, params)

    # Fetch current logger levels once; enrich each entry with its effective level.
    level_warnings: list[str] = []
    logger_levels = await get_logger_levels(client, level_warnings)

    formatted_entries = [
        _format_entry(entry, False, logger_levels) for entry in response
    ]
    result = _finalize_entry_list(
        formatted_entries,
        domain_norm,
        limit_int,
        offset_int,
        level_warnings,
    )
    # Core's rows have no options, whether or not the entry stores any.
    if include_opts and result["entries"]:
        result.setdefault("warnings", []).append(
            options_unread_warning(entry_count(len(result["entries"])))
        )
    return result


async def _fetch_rest_entries(client: Any, params: dict[str, str]) -> list[Any]:
    """Core's REST entry list, filtered by Core with ``params``."""
    response = await client._request(
        "GET", "/config/config_entries/entry", params=params or None
    )
    if not isinstance(response, list):
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "Unexpected response format from Home Assistant",
                context={"response_type": type(response).__name__},
            )
        )
    return response


async def _list_entries_from_component(
    client: Any,
    rows: list[dict[str, Any]],
    domain: str | None,
    include_opts: bool,
    limit_int: int,
    offset_int: int,
) -> dict[str, Any]:
    """List config entries from a component ``config_entries`` read.

    The component already filtered by ``domain`` (server-side) and
    materialized each entry's ``options`` on the row, so the read itself
    needs no per-entry OptionsFlow probe. ``options`` are raw persisted
    values (a field never set may be absent) and may contain
    ``"**redacted**"`` markers.
    With ``redact_secrets`` on they go through :func:`redact_component_options`.
    """
    level_warnings: list[str] = []
    logger_levels = await get_logger_levels(client, level_warnings)
    formatted_entries = [
        _format_entry(row, include_opts, logger_levels) for row in rows
    ]
    result = _finalize_entry_list(
        formatted_entries,
        domain,
        limit_int,
        offset_int,
        level_warnings,
    )
    if warnings := await redact_component_options(client, result["entries"]):
        result.setdefault("warnings", []).extend(warnings)
    return result


def _finalize_entry_list(
    formatted_entries: list[dict[str, Any]],
    domain: str | None,
    limit_int: int,
    offset_int: int,
    extra_warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Summarize and paginate formatted entries.

    Shared tail of the component and REST list paths so their
    response shapes stay identical.
    """
    # Group by state for summary (computed before pagination for full picture)
    state_summary: dict[str, int] = {}
    for entry in formatted_entries:
        state = entry.get("state", "unknown")
        state_summary[state] = state_summary.get(state, 0) + 1

    total_entries = len(formatted_entries)
    paginated_entries = formatted_entries[offset_int : offset_int + limit_int]

    result_data: dict[str, Any] = {
        "success": True,
        **build_pagination_metadata(
            total_entries, offset_int, limit_int, len(paginated_entries)
        ),
        "entries": paginated_entries,
        "state_summary": state_summary,
    }
    if domain:
        result_data["domain_filter"] = domain
    if extra_warnings:
        result_data.setdefault("warnings", []).extend(extra_warnings)
    return result_data


def _format_entry(
    entry: dict[str, Any],
    include_opts: bool,
    logger_levels: dict[str, int],
) -> dict[str, Any]:
    """Copy the entry row minus ``options``/``subentries``; add the tool's fields.

    Every other key passes through (Core's fields, plus the component's own on
    its path). ``options`` comes back when ``include_opts`` is set.
    """
    formatted_entry: dict[str, Any] = {
        key: value
        for key, value in entry.items()
        if key not in ("options", "subentries")
    }
    add_log_level(formatted_entry, entry.get("domain"), logger_levels)
    if include_opts:
        formatted_entry["options"] = entry["options"]

    return formatted_entry
