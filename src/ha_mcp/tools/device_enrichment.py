"""What ha_get_device adds to a single device's registry row, best-effort: what
uses it, its device automations, and its MQTT or radio integration's record."""

from typing import Any

from ..client.rest_client import HomeAssistantError
from .helpers import core_error_message
from .util_helpers import search_related


async def _core_answer(
    client: Any, message: dict[str, Any], label: str, warnings: list[str]
) -> Any:
    """Core's answer to ``message``, whole; None, with the reason named in
    ``warnings``, when Core does not give one, so a device answered without it
    is distinguishable from one Core has no record of (#1947)."""
    try:
        reply = await client.send_websocket_message(message)
    except HomeAssistantError as err:
        reason = str(err)
    else:
        if reply.get("success"):
            return reply.get("result")
        reason = core_error_message(reply.get("error") or "request failed")
    warnings.append(f"{label} unavailable: {reason}")
    return None


async def enrich_device_page(
    client: Any, device_id: str, device_info: dict[str, Any], warnings: list[str]
) -> None:
    """Add what Home Assistant's device page shows beside the registry row.

    ``related`` is Core's ``search/related`` answer (what uses the device) and
    ``device_automations`` holds Core's device triggers, conditions and
    actions, each passed through whole.
    """
    related = await search_related(client, "device", device_id, warnings)
    if related is not None:
        device_info["related"] = related
    automations: dict[str, Any] = {}
    # Core's three device-automation list commands, by the key each fills.
    for key, command in (
        ("triggers", "device_automation/trigger/list"),
        ("conditions", "device_automation/condition/list"),
        ("actions", "device_automation/action/list"),
    ):
        found = await _core_answer(
            client,
            {"type": command, "device_id": device_id},
            f"Device {key}",
            warnings,
        )
        if found is not None:
            automations[key] = found
    device_info["device_automations"] = automations


async def enrich_mqtt_debug_info(
    client: Any, device_id: str, device_info: dict[str, Any], warnings: list[str]
) -> None:
    """Add Core's ``mqtt/device/debug_info`` answer, whole: the topics each of
    the device's entities and triggers really use, which the MQTT info dialog
    shows."""
    found = await _core_answer(
        client,
        {"type": "mqtt/device/debug_info", "device_id": device_id},
        "MQTT debug info",
        warnings,
    )
    if found is not None:
        device_info["mqtt_debug_info"] = found


async def enrich_zha_metrics(
    client: Any, device_info: dict[str, Any], warnings: list[str]
) -> None:
    """Add ZHA's own record of the device, whole, as ``zha_device`` (link
    quality, network address, power source, neighbours, routes, signature)."""
    message = {"type": "zha/device", "ieee": device_info["ieee_address"]}
    found = await _core_answer(client, message, "ZHA device record", warnings)
    if found is not None:
        device_info["zha_device"] = found


async def enrich_zwave_status(
    client: Any, device_id: str, device_info: dict[str, Any], warnings: list[str]
) -> None:
    """Add Core's ``zwave_js/node_status`` answer, whole. Z-Wave JS resolves
    the node (a pre-provisioned device has none), so ``node_id`` is its too."""
    message = {"type": "zwave_js/node_status", "device_id": device_id}
    found = await _core_answer(client, message, "Z-Wave node status", warnings)
    if found is not None:
        device_info["node_id"] = found.get("node_id")
        device_info["node_status"] = found


async def enrich_matter_diagnostics(
    client: Any, device_id: str, device_info: dict[str, Any], warnings: list[str]
) -> None:
    """Add Core's ``matter/node_diagnostics`` answer, whole."""
    message = {"type": "matter/node_diagnostics", "device_id": device_id}
    found = await _core_answer(client, message, "Matter node diagnostics", warnings)
    if found is not None:
        device_info["node_diagnostics"] = found
