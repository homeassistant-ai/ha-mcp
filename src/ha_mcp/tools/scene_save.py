"""The config write of ``ha_config_set_scene``: save, reload, new hash."""

from __future__ import annotations

from typing import Any

from ..client.rest_client import HomeAssistantError
from .component_api import component_absent
from .config_write_helpers import config_reload_waiter
from .helpers import read_or_warn, step_error
from .scene_checks import not_one_scene_warnings
from .stored_items import read_stored, save_stored


async def _save_over_rest(
    client: Any, config: dict[str, Any], scene_id: str, key: str, activate: bool
) -> tuple[dict[str, Any], bool]:
    async with config_reload_waiter(
        client, "scene_reloaded", enabled=activate
    ) as wait_for_reload:
        result: dict[str, Any] = await client.upsert_scene_config(
            config, scene_id, resolved_id=key
        )
        reloaded = await wait_for_reload()
    # With the component, Core's scene schema refused such a body unwritten.
    if component_absent(client) and (warnings := not_one_scene_warnings(config, key)):
        result["warnings"] = warnings
    return result, bool(reloaded)


async def _read_back(client: Any, key: str, result: dict[str, Any]) -> None:
    warnings: list[str] = result.pop("warnings", [])
    stored = await read_or_warn(
        read_stored(client, "scene", key),
        None,
        warnings,
        "the saved scene",
        after_write=True,
    )
    result["config_hash"] = stored.version if stored else None
    if warnings:
        result["warnings"] = warnings


async def save_scene(
    client: Any,
    config: dict[str, Any],
    scene_id: str,
    key: str,
    version: str | None,
    activate: bool,
    *,
    read_back: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Save ``config`` under ``key`` through Core's editor, which saves over
    ``version`` alone when one is given, or else through its REST API, which
    compares nothing. ``scene_id`` names a scene without a name.

    Returns the result and whether to activate the scene: before the reload the
    save started, it would still set its previous states, so without that
    reload's end the scenes are reloaded here. The editor answers with the new
    ``config_hash``; the REST API costs another read for it (``read_back``).
    """
    config.setdefault("name", scene_id.removeprefix("scene."))
    saved = await save_stored(client, "scene", key, config, version)
    if saved is not None:
        result: dict[str, Any] = {"scene_id": key, "config_hash": saved.version}
        reloaded = saved.reload_error is None
        if not activate:
            saved.warn_not_loaded(result)
    else:
        result, reloaded = await _save_over_rest(
            client, config, scene_id, key, activate
        )
        if read_back:
            await _read_back(client, key, result)
    if activate and not reloaded:
        try:
            result["reload"] = await client.call_service("scene", "reload", answer=True)
        except HomeAssistantError as e:
            result["activated"] = activate = False
            result["activation_error"] = step_error(e)
    return result, activate
