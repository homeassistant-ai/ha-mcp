"""An app's changelog, documentation, availability and saved-options check.

Read over Core's own Supervisor client: Core's ``supervisor/api`` command
parses every answer as JSON, so the changelog and documentation (plain text)
are out of its reach. Supervisor's own messages come back as it sent them.
"""

import asyncio
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.hassio import is_hassio

PARTS = ("changelog", "documentation", "availability", "options_check")


async def _part(client: Any, part: str, slug: str) -> dict[str, Any]:
    from aiohasupervisor.exceptions import SupervisorBadRequestError, SupervisorError

    try:
        if part == "changelog":
            return {"text": await client.store.addon_changelog(slug)}
        if part == "documentation":
            return {"text": await client.store.addon_documentation(slug)}
        if part == "availability":
            try:
                await client.store.addon_availability(slug)
            except SupervisorBadRequestError as exc:
                # Supervisor refuses the check with the reason it cannot
                # install the app here.
                return {
                    "available": False,
                    "reason": str(exc),
                    "error_key": exc.error_key,
                }
            return {"available": True}
        # An empty body makes Supervisor check the options it has saved.
        checked = await client.addons.addon_config_validate(slug, {})
        return dict(checked.to_dict())
    except SupervisorError as exc:
        return {
            "error": str(exc) or type(exc).__name__,
            "error_key": exc.error_key,
        }


async def _prepare(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    if not is_hassio(hass):
        return {"unavailable": True}
    from homeassistant.components.hassio import get_supervisor_client

    client = get_supervisor_client(hass)
    # Side by side: the server's wait for the reply covers all parts at once.
    answers = await asyncio.gather(
        *(_part(client, part, msg["slug"]) for part in msg["parts"])
    )
    return dict(zip(msg["parts"], answers, strict=True))


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    return [
        (
            {
                vol.Required("type"): "ha_mcp_tools/app_details",
                vol.Required("slug"): vol.Match(
                    re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*\Z")
                ),
                vol.Required("parts"): vol.All(
                    [vol.In(PARTS)], vol.Length(min=1), vol.Unique()
                ),
            },
            lambda hass, msg, **result: result,
            _prepare,
        )
    ]
