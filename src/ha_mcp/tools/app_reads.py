"""Supervisor reads behind ``ha_get_app``."""

import asyncio
from collections import Counter
from collections.abc import Sequence
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantClient
from ..errors import create_validation_error
from ..redaction import (
    redact_addon_info,
    redact_refused_options,
    redaction_enabled,
)
from .app_supervisor_calls import (
    _bounded_supervisor_text,
    _supervisor_api_call,
    _validate_supervisor_slug,
)
from .component_advice import component_remedy
from .component_api import ask_component
from .helpers import extract_tool_error_message, raise_tool_error


async def get_addon_info(client: HomeAssistantClient, slug: str) -> dict[str, Any]:
    """Supervisor's info on one app under ``addon``. With ``redact_secrets`` on,
    its secret options are replaced, and ``warnings`` can say what that missed."""
    return _info_result(await _read_info(client, slug))


async def _read_info(client: HomeAssistantClient, slug: str) -> dict[str, Any]:
    _validate_supervisor_slug(slug)
    response = await _supervisor_api_call(client, f"/addons/{slug}/info")
    addon: dict[str, Any] = response["result"]
    return addon


def _info_result(addon: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"success": True, "addon": addon}

    if redaction_enabled():
        result["addon"], warnings = redact_addon_info(addon)
        if warnings:
            result["warnings"] = warnings

    return result


async def get_addon_details(
    client: HomeAssistantClient, slug: str, include: Sequence[str]
) -> dict[str, Any]:
    """``get_addon_info``, plus the ``include`` parts the component reads over
    Core's own Supervisor client (``ha_mcp_tools/app_details``)."""
    raw = await _read_info(client, slug)
    result = _info_result(raw)
    if not include:
        return result
    parts = list(dict.fromkeys(include))
    warnings: list[str] = result.setdefault("warnings", [])
    # Supervisor resolves ``self`` for the app that asks. The component asks
    # from Core, so it needs the app's own slug.
    reply = await ask_component(client, "app_details", slug=raw["slug"], parts=parts)
    if reply is None:
        warnings.append(
            f"{', '.join(parts)} need the ha_mcp_tools component, which did not "
            f"serve them. {component_remedy()}"
        )
    elif reply.get("unavailable"):
        warnings.append("Home Assistant reports no Supervisor to read them from")
    else:
        for part, answer in reply.items():
            if "error" in answer:
                warnings.append(f"Supervisor refused the {part}: {answer['error']}")
            if "text" in answer:
                result[part] = _bounded_supervisor_text(answer["text"])
            elif "message" in answer:
                message = redact_refused_options(answer["message"])
                result[part] = {**answer, "message": message}
            else:
                result[part] = answer
    if not warnings:
        del result["warnings"]
    return result


def reject_unused_filters(
    source: str | None,
    slug: str | None,
    include_stats: bool,
    repository: str | None,
    query: str | None,
) -> None:
    """Refuse a filter or statistics the asked read has no use for. ``source``
    beside ``slug`` is allowed: the app's details are the same whatever it says."""
    unused = [
        name
        for name, value, wanted in (
            ("include_stats", include_stats, "installed"),
            ("repository", repository, "available"),
            ("query", query, "available"),
        )
        if value and (slug or (source or "installed") != wanted)
    ]
    if unused:
        raise_tool_error(
            create_validation_error(
                f"This read cannot use {' and '.join(unused)}: include_stats needs "
                "source='installed', repository and query need source='available', "
                "and none of them goes with slug.",
                parameter=unused[0],
            )
        )


async def list_addons(
    client: HomeAssistantClient, include_stats: bool = False
) -> dict[str, Any]:
    """Supervisor's installed apps, each row as Supervisor lists it, with
    ``stats`` from ``/addons/<slug>/stats`` when asked.

    Every app is asked: which of them has statistics is Supervisor's to say. Its
    refusal, such as for a stopped app, goes into ``warnings``; Core, where the
    call goes through it, logs each one as an error.
    """
    response = await _supervisor_api_call(client, "/addons")
    addons: list[dict[str, Any]] = response["result"].get("addons", [])

    stats_warnings: list[str] = []
    if include_stats:

        async def _with_stats(addon: dict[str, Any]) -> dict[str, Any]:
            slug = addon["slug"]
            try:
                reply = await _supervisor_api_call(
                    client, f"/addons/{slug}/stats", refusal_expected=True
                )
            except ToolError as exc:
                reason = extract_tool_error_message(exc)
                stats_warnings.append(
                    f"Statistics unavailable for app {slug!r}: {reason}"
                )
                return {**addon, "stats": None}
            return {**addon, "stats": reply["result"]}

        addons = await asyncio.gather(*map(_with_stats, addons))

    states = Counter(str(addon.get("state")) for addon in addons)
    result: dict[str, Any] = {
        "success": True,
        "addons": addons,
        "summary": {
            "total_installed": len(addons),
            "states": dict(states),
            "updates_available": sum(
                1 for addon in addons if addon.get("update_available")
            ),
        },
    }
    if stats_warnings:
        result["warnings"] = stats_warnings
    return result


async def list_available_addons(
    client: HomeAssistantClient,
    repository: str | None = None,
    query: str | None = None,
) -> dict[str, Any]:
    """Supervisor's store, each app and repository as Supervisor lists it.

    ``repository`` keeps the apps of one repository slug; ``query`` keeps the
    apps whose name or description contains it, case ignored.
    """
    response = await _supervisor_api_call(client, "/store")
    data = response["result"]
    repositories: list[dict[str, Any]] = data.get("repositories", [])
    needle = query.lower() if query else None
    addons = [
        addon
        for addon in data.get("addons", [])
        if (not repository or addon.get("repository") == repository)
        and (
            needle is None
            or needle in (addon.get("name") or "").lower()
            or needle in (addon.get("description") or "").lower()
        )
    ]
    installed = sum(1 for addon in addons if addon.get("installed"))
    return {
        "success": True,
        "repositories": repositories,
        "addons": addons,
        "summary": {
            "total_available": len(addons),
            "installed": installed,
            "not_installed": len(addons) - installed,
            "repository_count": len(repositories),
        },
        "filters_applied": {"repository": repository, "query": query},
    }


def note_unstored_options(
    response: dict[str, Any], sent: dict[str, Any] | None, stored: dict[str, Any]
) -> None:
    """Name the options sent with a value that the options Supervisor reports
    after the save do not hold."""
    if ignored := [
        name
        for name, value in (sent or {}).items()
        if value is not None and name not in stored
    ]:
        response["ignored_fields"] = ignored
        response.setdefault("warnings", []).append(
            f"Supervisor did not store {', '.join(ignored)}: the options it "
            "reports after the save leave "
            f"{'it' if len(ignored) == 1 else 'them'} out."
        )
