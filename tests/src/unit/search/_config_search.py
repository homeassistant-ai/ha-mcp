"""Set up configurations and search them, for the ``ha_mcp_tools/search`` tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util.yaml import dump
from pytest_homeassistant.typing import MockHAClientWebSocket

from .._component_core import ws_result


def yaml_automation(
    alias: str, *, item_id: str | None = None, **data: Any
) -> dict[str, Any]:
    """An automation config; one without ``item_id`` is YAML-only to the search."""
    config: dict[str, Any] = {
        "alias": alias,
        "triggers": [{"trigger": "event", "event_type": "probe"}],
        "actions": [{"action": "notify.x", "data": data}],
    }
    if item_id is not None:
        config["id"] = item_id
    return config


async def config_search(ws: MockHAClientWebSocket, **params: Any) -> Any:
    return await ws_result(ws, "ha_mcp_tools/search", **params)


async def write_blueprint(
    hass: HomeAssistant, domain: str, body: Any, inputs: dict[str, Any] | None = None
) -> None:
    blueprint = {
        "blueprint": {"name": "Probe", "domain": domain, "input": inputs or {}}
    }
    path = Path(hass.config.path(f"blueprints/{domain}/probe.yaml"))

    def write() -> None:
        path.parent.mkdir(parents=True)
        path.write_text(dump(blueprint | body))

    await hass.async_add_executor_job(write)
