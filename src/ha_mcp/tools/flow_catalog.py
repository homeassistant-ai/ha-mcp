"""What Home Assistant can create: the helper types behind its Create helper
dialog, and Core's own search of what has a config flow to set it up.

The helper types are read from Core's ``integration/descriptions``, the
frontend's catalog: Core's and the custom integrations' entries, each with its
name and ``categories`` as Core sends them, and a name Core translates read
from its ``title`` strings.
"""

from __future__ import annotations

from typing import Any, NamedTuple, NoReturn

from ..errors import ErrorCode, create_error_response
from .component_api import ask_component, component_absent
from .config_helpers.schemas import SIMPLE_HELPER_TYPES
from .flow_translations import configured_language, fetch_flow_strings
from .helper_flows import integration_descriptions
from .helpers import raise_tool_error


class _Row(NamedTuple):
    domain: str
    meta: dict[str, Any]


async def _names(
    client: Any, descriptions: dict[str, Any], rows: list[_Row]
) -> tuple[dict[str, str], list[str]]:
    """The name Core shows for each row, and a warning when the names Core
    translates could not be read."""
    translated = set(descriptions["core"]["translated_name"])
    wanted = sorted({r.domain for r in rows if not r.meta.get("name")} & translated)
    titles: dict[str, Any] = {}
    warnings: list[str] = []
    if wanted:
        language, unread = await configured_language(client, "Names")
        found = await fetch_flow_strings(client, wanted, "title", language=language)
        if unread:
            warnings.append(unread)
        if found is None:
            warnings.append(
                "Home Assistant's translated names could not be read; those "
                "rows are named by their domain"
            )
        titles = found or {}
    names = {
        r.domain: str(
            r.meta.get("name") or titles.get(f"component.{r.domain}.title") or r.domain
        )
        for r in rows
    }
    return names, warnings


def _in_category(row: _Row, category: str | None) -> bool:
    """A category matches itself and its subcategories (``helpers`` finds
    ``helpers.store_value``); a subcategory matches only itself. This is the
    server's own filter: Core's search matches a top-level category only."""
    if category is None:
        return True
    categories = row.meta.get("categories") or []
    return any(
        c == category or str(c).partition(".")[0] == category for c in categories
    )


def _category_hint(rows: list[_Row], category: str | None) -> list[str]:
    """Name the categories there are, when ``category`` itself matches none."""
    if category is None or any(_in_category(r, category) for r in rows):
        return []
    known = sorted(
        {str(c).partition(".")[0] for r in rows for c in r.meta.get("categories") or []}
    )
    return [f"No entry has category {category!r}. Categories here: {', '.join(known)}"]


async def helper_catalog(
    client: Any, helper_type: str, category: str | None
) -> dict[str, Any]:
    """The helper types Home Assistant's Create helper dialog offers that
    ha_config_set_helper creates (a helper flow, or a storage helper),
    ``helper_type`` one of them or ``all``."""
    descriptions = await integration_descriptions(client)
    # Core drops its own entry for a domain a custom integration replaces.
    helpers = descriptions["core"]["helper"] | descriptions["custom"]["helper"]
    rows = [
        _Row(domain, meta)
        for domain, meta in helpers.items()
        if meta.get("config_flow") or domain in SIMPLE_HELPER_TYPES
    ]
    matched = [
        r
        for r in rows
        if _in_category(r, category) and helper_type in ("all", r.domain)
    ]
    names, warnings = await _names(client, descriptions, matched)
    catalog = sorted(
        (
            {
                "helper_type": r.domain,
                "name": names[r.domain],
                "categories": r.meta.get("categories") or [],
                "config_flow": bool(r.meta.get("config_flow")),
            }
            for r in matched
        ),
        key=lambda row: str(row["name"]).casefold(),
    )
    warnings += _category_hint(rows, category)
    if helper_type != "all" and not any(r.domain == helper_type for r in rows):
        warnings.append(
            f"{helper_type} is not in Home Assistant's Create helper dialog; "
            "ha_config_set_helper creates it all the same."
        )
    response: dict[str, Any] = {
        "success": True,
        "count": len(catalog),
        "catalog": catalog,
    }
    if warnings:
        response["warnings"] = warnings
    return response


async def search_integrations(client: Any, **search: Any) -> dict[str, Any]:
    """Core's own search of what can be set up (``config__search_integrations``),
    run by the component: ``search`` and the answer pass through as they are."""
    reply = await ask_component(
        client,
        "integration_search",
        search={key: value for key, value in search.items() if value is not None},
    )
    if reply is None:
        if component_absent(client):
            code = ErrorCode.COMPONENT_NOT_INSTALLED
            state = "is missing"
        else:
            # No WebSocket connection or, under legacy_component_fallback, an
            # outdated or failed component.
            code = ErrorCode.COMPONENT_COMMAND_FAILED
            state = "is outdated, unreachable or failed (see the server log)"
        raise_tool_error(
            create_error_response(
                code,
                "catalog=True runs Home Assistant's own integration search "
                f"through the ha_mcp_tools custom component, which {state}.",
            )
        )
    if not reply["ok"]:
        error = reply["error"]
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_FAILED,
                str(error.get("error_text") or error.get("error")),
                context={"core_error": error},
            )
        )
    return {"success": True, **reply["answer"]}


def refuse_without_catalog(parameter: str) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"{parameter} applies only with catalog=True.",
            suggestions=[f"Pass catalog=True, or drop {parameter}"],
        )
    )


def warn_ignored(response: dict[str, Any], given: dict[str, Any]) -> dict[str, Any]:
    """Add a warning naming each parameter set alongside catalog=True that a
    catalog does not use."""
    ignored = [name for name, value in given.items() if value not in (None, False)]
    if ignored:
        response.setdefault("warnings", []).append(
            f"{', '.join(ignored)} ignored: catalog=True lists what can be set "
            "up, not what is configured"
        )
    return response
