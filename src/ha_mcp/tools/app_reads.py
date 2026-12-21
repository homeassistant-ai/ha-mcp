"""Supervisor reads behind ``ha_get_app``, and its refusals of an app's options."""

import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantClient
from ..redaction import (
    redact_addon_info,
    redact_refused_options,
    redaction_enabled,
)
from .app_supervisor_calls import (
    _bounded_supervisor_text,
    _is_valid_supervisor_slug,
    _supervisor_api_call,
    _validate_supervisor_slug,
)
from .component_advice import component_remedy
from .component_api import ask_component
from .helpers import structured_error_body, tool_error_from_response

logger = logging.getLogger(__name__)


async def get_addon_info(client: HomeAssistantClient, slug: str) -> dict[str, Any]:
    """Get detailed info for a specific app (add-on).

    Args:
        client: Home Assistant REST client
        slug: App slug (e.g., "<prefix>_nodered")

    Returns:
        Supervisor's info on the app under ``addon``.
    """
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


async def post_checking_options(
    client: HomeAssistantClient,
    endpoint: str,
    data: dict[str, Any] | None,
    timeout: int | None = None,
) -> None:
    """POST to an endpoint where Supervisor checks the app's options; its
    refusal is raised without the options it prints when secrets are redacted."""
    try:
        await _supervisor_api_call(
            client, endpoint, method="POST", data=data, timeout=timeout
        )
    except ToolError as exc:
        payload = structured_error_body(exc)
        if payload is None:
            raise
        error = payload["error"]
        error["message"] = redact_refused_options(error["message"])
        raise tool_error_from_response(payload) from exc


async def get_addon_details(
    client: HomeAssistantClient, slug: str, include: Sequence[str]
) -> dict[str, Any]:
    """``get_addon_info``, plus the ``include`` parts the component reads over
    Core's own Supervisor client (``ha_mcp_tools/app_details``)."""
    raw = await _read_info(client, slug)
    result = _info_result(raw)
    if not include:
        return result
    include = list(dict.fromkeys(include))
    warnings: list[str] = result.setdefault("warnings", [])
    addon = result["addon"]
    # Supervisor answers a missing changelog or documentation with a 200 and
    # its own "not found" text, so what ``info`` says is missing is not asked
    # for. Its info on an app that is not installed has no ``changelog`` flag,
    # so it is asked, and either text is the result.
    parts = [part for part in include if addon.get(part) is not False]
    warnings.extend(
        f"Supervisor does not list a {part} for app {slug!r}"
        for part in include
        if part not in parts
    )
    reply = (
        # Supervisor resolves ``self`` for the app that asks. The component asks
        # from Core, so it needs the app's own slug.
        await ask_component(client, "app_details", slug=raw["slug"], parts=parts)
        if parts
        else {}
    )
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


def _running_addon_slugs(addons: list[dict[str, Any]]) -> list[str]:
    """Return valid slugs for installed apps that Supervisor reports as started."""
    running_slugs: list[str] = []
    for addon in addons:
        if addon.get("state") != "started":
            continue
        slug = addon.get("slug")
        if not isinstance(slug, str) or not _is_valid_supervisor_slug(slug):
            raise TypeError("Supervisor returned a running app without a valid slug")
        running_slugs.append(slug)
    return running_slugs


async def list_addons(
    client: HomeAssistantClient, include_stats: bool = False
) -> dict[str, Any]:
    """Supervisor's installed apps, each row as Supervisor lists it, with
    ``stats`` from ``/addons/<slug>/stats`` when asked.

    Only started apps are asked, as on the Apps page: Supervisor refuses
    statistics for an app that is not running, and Core, where the call goes
    through it, logs each refusal as an error.
    """
    response = await _supervisor_api_call(client, "/addons")
    addons: list[dict[str, Any]] = response["result"].get("addons", [])

    stats_warnings: list[str] = []
    if include_stats:

        async def _fetch_stats(slug: str) -> tuple[str, dict[str, Any] | None]:
            try:
                reply = await _supervisor_api_call(client, f"/addons/{slug}/stats")
            except ToolError as exc:
                warning = f"Statistics unavailable for app {slug!r}: {exc}"
                logger.warning("%s", warning)
                stats_warnings.append(warning)
                return slug, None
            return slug, reply["result"]

        stats_by_slug = dict(
            await asyncio.gather(
                *[_fetch_stats(slug) for slug in _running_addon_slugs(addons)]
            )
        )
        addons = [
            {**addon, "stats": stats_by_slug.get(addon["slug"])} for addon in addons
        ]
        if skipped := [
            f"{addon['slug']} ({addon['state']})"
            for addon in addons
            if addon["slug"] not in stats_by_slug
        ]:
            stats_warnings.append(
                f"No statistics for apps that are not started: {', '.join(skipped)}"
            )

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
