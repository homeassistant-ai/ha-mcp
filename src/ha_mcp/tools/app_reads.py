"""Supervisor reads behind ``ha_get_app``: one app's details and the lists."""

import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantClient
from ..redaction import (
    redact_addon_info,
    redaction_enabled,
    scrub_addon_option_values,
)
from .app_supervisor_calls import (
    _bounded_supervisor_text,
    _is_valid_supervisor_slug,
    _supervisor_api_call,
    _validate_supervisor_slug,
)
from .component_advice import component_remedy
from .component_api import ask_component

logger = logging.getLogger(__name__)


async def get_addon_info(client: HomeAssistantClient, slug: str) -> dict[str, Any]:
    """Get detailed info for a specific app (add-on).

    Args:
        client: Home Assistant REST client
        slug: App slug (e.g., "<prefix>_nodered")

    Returns:
        Dictionary with app details including ingress info, state, options, etc.
        Top-level ``log_level`` is surfaced when the app exposes one via its
        Supervisor options or schema (e.g., ``"debug"``, ``"info"``, etc.).
    """
    return _info_result(await _read_info(client, slug), slug)


async def _read_info(client: HomeAssistantClient, slug: str) -> dict[str, Any]:
    _validate_supervisor_slug(slug)
    response = await _supervisor_api_call(client, f"/addons/{slug}/info")
    addon: dict[str, Any] = response["result"]
    return addon


def _info_result(addon: dict[str, Any], slug: str) -> dict[str, Any]:
    result: dict[str, Any] = {"success": True, "addon": addon}

    if redaction_enabled():
        result["addon"], warnings = redact_addon_info(addon, slug)
        if warnings:
            result["warnings"] = warnings

    # Extracted AFTER redaction so an app (add-on) that schema-marks log_level as
    # a password surfaces the sentinel here, never the live value.
    log_level = _extract_addon_log_level(result["addon"])
    if log_level is not None:
        result["log_level"] = log_level

    return result


_TEXT_PARTS = ("changelog", "documentation")


async def get_addon_details(
    client: HomeAssistantClient, slug: str, include: Sequence[str]
) -> dict[str, Any]:
    """``get_addon_info``, plus the ``include`` parts the component reads over
    Core's own Supervisor client (``ha_mcp_tools/app_details``)."""
    raw = await _read_info(client, slug)
    result = _info_result(raw, slug)
    if not include:
        return result
    include = list(dict.fromkeys(include))
    warnings: list[str] = result.setdefault("warnings", [])
    addon = result["addon"]
    # Supervisor answers a missing changelog or documentation with a 200 and
    # its own "not found" text, so ask only for what ``info`` says exists. Its
    # info on an app that is not installed has no ``changelog`` flag.
    parts = [
        part for part in include if part not in _TEXT_PARTS or addon.get(part) is True
    ]
    warnings.extend(
        f"Supervisor does not list a {part} for app {slug!r}"
        for part in include
        if part not in parts
    )
    reply = (
        # ``self`` names the calling app only on Supervisor's ``/addons`` API;
        # the store routes the component reads know it by its own slug.
        await ask_component(
            client, "app_details", slug=raw.get("slug") or slug, parts=parts
        )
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
            elif part == "options_check" and redaction_enabled():
                message = scrub_addon_option_values(
                    answer.get("message", ""), raw, slug
                )
                result[part] = {**answer, "message": message}
            else:
                result[part] = answer
    if not warnings:
        del result["warnings"]
    return result


def _extract_addon_log_level(addon: dict[str, Any]) -> str | None:
    """Return the app (add-on)'s configured log level, if any.

    Checks the app's current options first (``options.log_level`` — what the
    user set), then falls back to the schema (Supervisor serializes ``schema``
    as a list of ``{name, type, ...}`` field descriptors) so apps that ship a
    log_level option without a value still surface ``"default"``. Returns
    ``None`` when the app exposes no log_level option at all.

    The lower-case ``"default"`` is the literal Supervisor sentinel.
    """
    options = addon.get("options")
    if isinstance(options, dict):
        level = options.get("log_level")
        if isinstance(level, str) and level.strip():
            return level

    schema = addon.get("schema")
    if isinstance(schema, list) and any(
        isinstance(item, dict) and item.get("name") == "log_level" for item in schema
    ):
        return "default"

    return None


def _running_addon_slugs(addons: list[dict[str, Any]]) -> list[str]:
    """Return valid slugs for installed apps that Supervisor reports as running."""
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
    ``stats`` from ``/addons/<slug>/stats`` for a running app when asked."""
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
            {**addon, "stats": stats_by_slug.get(addon.get("slug", ""))}
            for addon in addons
        ]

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
