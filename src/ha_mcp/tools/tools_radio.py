"""Radio management tool: ``ha_manage_radio``.

Sends a radio integration's own WebSocket commands: Z-Wave (``zwave_js/``),
Zigbee (``zha/``), Matter (``matter/``) and Thread (``thread/`` and
``otbr/``). Each command goes over the integration command bridge
``ha_set_integration(ws_command=...)`` uses, so Core validates it against its
own schema. This tool adds what that bridge leaves to the caller: the config
entry it routes the command through (data's entry_id, else the first loaded
one), a device or entity as the command's target, and a listing of the
radio's commands and config entries.

Services (``zwave_js.ping``, the ZHA cluster services) go through
``ha_call_service``, firmware installs through ``ha_manage_updates``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..errors import ErrorCode, create_error_response
from .coercion import JSON_STRING_COERCION
from .component_config_entries import fetch_config_entries
from .component_devices import fetch_device_via_component
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_core_refusal,
    raise_tool_error,
    register_tool_methods,
)
from .integration_ws_commands import list_ws_commands, send_ws_command
from .tool_hints import write_hints

#: The integrations whose commands each radio sends.
_RADIO_DOMAINS: dict[str, tuple[str, ...]] = {
    "zwave": ("zwave_js",),
    "zigbee": ("zha",),
    "matter": ("matter",),
    "thread": ("thread", "otbr"),
}

#: Commands that remove a device from the network, remove a group, link or
#: dataset, reset or restore a controller, or move the network; each runs only
#: with confirm=True.
_CONFIRM_COMMANDS = frozenset(
    {
        "zwave_js/hard_reset_controller",
        "zwave_js/remove_failed_node",
        "zwave_js/remove_node",
        "zwave_js/replace_failed_node",
        "zwave_js/restore_nvm",
        "zwave_js/unprovision_smart_start_node",
        "zha/devices/unbind",
        "zha/group/remove",
        "zha/groups/unbind",
        "zha/network/backups/restore",
        "zha/network/change_channel",
        "matter/remove_matter_fabric",
        "thread/delete_dataset",
        "otbr/create_network",
        "otbr/set_channel",
        "otbr/set_network",
    }
)

#: The data field a device target fills; Thread commands target no device.
_DEVICE_FIELD = {"zwave": "device_id", "zigbee": "ieee", "matter": "device_id"}


async def _ws_read(client: Any, message: dict[str, Any]) -> Any:
    """One registry read over WebSocket; Core's refusal raises."""
    result = await client.send_websocket_message(message)
    if not result.get("success"):
        raise_core_refusal(
            f"{message['type']} failed", result, {"ws_type": message["type"]}
        )
    return result.get("result")


async def _entries(client: Any, domain: str) -> list[dict[str, Any]]:
    """The config entries of ``domain``, as Core serializes them.

    Core filters by domain, through the component's ``config_entries`` read
    or, without the component, ``config_entries/get``.
    """
    read = await fetch_config_entries(client, domain=domain)
    rows = (
        read.rows
        if read is not None
        else await _ws_read(client, {"type": "config_entries/get", "domain": domain})
    )
    return list(rows or [])


async def resolve_entry_id(client: Any, domain: str) -> str | None:
    """The first loaded config entry of ``domain``; None when none is loaded."""
    return next(
        (
            str(e["entry_id"])
            for e in await _entries(client, domain)
            if e.get("state") == "loaded"
        ),
        None,
    )


async def _resolve_ieee(client: Any, device_id: str) -> str:
    """A ZHA device's IEEE address, from its device registry identifiers.

    The component's ``device_get`` reads the one device; without it the whole
    ``config/device_registry/list`` is scanned.
    """
    found = await fetch_device_via_component(client, device_id)
    if found is not None:
        devices = [found["device"]] if isinstance(found.get("device"), dict) else []
    else:
        devices = await _ws_read(client, {"type": "config/device_registry/list"})
    device: dict[str, Any] = next(
        (d for d in devices or [] if d.get("id") == device_id), {}
    )
    for kind, value, *_ in device.get("identifiers", []):
        if kind == "zha":
            return str(value)
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Device '{device_id}' is not a ZHA Zigbee device (no IEEE address found)",
            context={"device_id": device_id, "radio": "zigbee"},
            suggestions=[
                "Pass a ZHA device_id (ha_get_device reports integration_type 'zha')",
                "Zigbee2MQTT devices are not managed here; use the MQTT tools",
            ],
        )
    )
    raise AssertionError  # py/mixed-returns terminal: raise_tool_error is NoReturn


def _without_thread_credentials(result: Any) -> Any:
    """``otbr/info`` without each router's active dataset, which holds the
    Thread network key and PSKc (as ``ha_get_system_health``'s thread_network)."""
    if not isinstance(result, dict):
        return result
    return {
        router: {k: v for k, v in info.items() if k != "active_dataset_tlvs"}
        if isinstance(info, dict)
        else info
        for router, info in result.items()
    }


class RadioTools:
    """``ha_manage_radio`` and its target resolution."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def _resolve_entity_device(self, entity_id: str) -> str:
        """Resolve an entity_id to its device_id via the entity registry.

        Uses HA's targeted ``config/entity_registry/get`` (single-entity
        lookup) rather than pulling the whole registry list to find one row.
        """
        result = await self._client.send_websocket_message(
            {"type": "config/entity_registry/get", "entity_id": entity_id}
        )
        if result.get("success"):
            device_id = (result.get("result") or {}).get("device_id")
            if device_id:
                return str(device_id)
        elif result.get("error_code") != "not_found":
            raise_core_refusal(
                "Entity registry lookup failed", result, {"entity_id": entity_id}
            )
        raise_tool_error(
            create_error_response(
                ErrorCode.ENTITY_NOT_FOUND,
                f"Entity '{entity_id}' not found or has no associated device",
                context={"entity_id": entity_id},
                suggestions=["Use ha_search() to find a valid entity_id"],
            )
        )
        raise AssertionError  # py/mixed-returns terminal: raise_tool_error is NoReturn

    async def _list(self, radio: str) -> dict[str, Any]:
        """The radio's commands with Core's request schemas, and each
        integration's config entries with their state."""
        out: dict[str, Any] = {
            "success": True,
            "radio": radio,
            "entries": {},
            "commands": {},
        }
        for domain in _RADIO_DOMAINS[radio]:
            out["entries"][domain] = [
                {k: e.get(k) for k in ("entry_id", "title", "state")}
                for e in await _entries(self._client, domain)
            ]
            listing = await list_ws_commands(self._client, domain)
            if listing["status"] == "available":
                out["commands"][domain] = listing["commands"]
                warnings = listing["warnings"]
                if not listing["commands"]:
                    # Z-Wave JS, ZHA and Matter register theirs once an entry loads.
                    warnings = [f"{domain} has no commands: no config entry is loaded"]
            else:
                warnings = [f"{domain} commands not listed: {listing['reason']}"]
            if warnings:
                out.setdefault("warnings", []).extend(warnings)
        return out

    async def _target(
        self, radio: str, device_id: str | None, entity_id: str | None
    ) -> tuple[str, str] | None:
        """The data field and value a device or entity target fills."""
        if entity_id and not device_id:
            device_id = await self._resolve_entity_device(entity_id)
        if not device_id:
            return None
        field = _DEVICE_FIELD.get(radio)
        if field is None:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "Thread and OTBR commands take no device",
                    context={"radio": radio, "device_id": device_id},
                )
            )
        if field == "ieee":
            return field, await _resolve_ieee(self._client, device_id)
        return field, device_id

    @tool(
        name="ha_manage_radio",
        tags={"Radio Management", "Z-Wave", "Zigbee", "Matter", "Thread"},
        annotations=write_hints(
            "Manage Radios (Z-Wave / Zigbee / Matter / Thread)",
            destructive=True,
            idempotent=False,
            open_world=False,
        ),
    )
    @log_tool_usage
    async def ha_manage_radio(
        self,
        radio: Annotated[
            Literal["zwave", "zigbee", "matter", "thread"],
            Field(description="Which radio to manage."),
        ],
        command: Annotated[
            str | None,
            Field(
                description=(
                    "The radio integration's WebSocket command, e.g. "
                    "'zwave_js/node_status', 'zha/devices/permit', "
                    "'matter/node_diagnostics', 'otbr/info'. Omit to list the "
                    "radio's commands with their request schemas."
                ),
                default=None,
            ),
        ] = None,
        data: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "The command's fields, without 'type' and 'id', as its "
                    "schema in the listing names them."
                ),
                default=None,
            ),
        ] = None,
        device_id: Annotated[
            str | None,
            Field(
                description=(
                    "Target device: filled in as the command's device_id "
                    "(Z-Wave, Matter) or as the device's ieee (Zigbee)."
                ),
                default=None,
            ),
        ] = None,
        entity_id: Annotated[
            str | None,
            Field(
                description="Target the device behind this entity, as device_id does.",
                default=None,
            ),
        ] = None,
        confirm: Annotated[
            bool,
            Field(
                description=(
                    "Must be true for a command that removes a device from the "
                    "network, removes a group, link or dataset, resets or restores "
                    "a controller, or moves the network, "
                    "e.g. 'zwave_js/remove_node', 'zha/network/change_channel', "
                    "'thread/delete_dataset'; such a command is refused without it."
                ),
                default=False,
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Manage Z-Wave, Zigbee (ZHA), Matter and Thread through their integrations' own WebSocket commands.

        Not for services such as zwave_js.ping or the ZHA cluster services:
        call those with ha_call_service. Install firmware with ha_manage_updates.
        ha_get_device and ha_get_system_health read device and network
        status without managing anything.

        Use it for node status, inclusion and exclusion, interview and
        reconfigure, configuration parameters, groups and bindings, cluster
        reads, commissioning, fabrics, network backup and channel, Thread
        datasets and border routers. Core validates each call against the
        command's schema and answers with its own error text. The listing of
        commands needs the ha_mcp_tools component; the listing also gives each
        integration's config entries with their state. Controller commands
        take a loaded entry's entry_id in data (the tool does not fill it in);
        with several controllers, pick the one to act on.

        Caveats: commands whose answer arrives as events are refused:
        subscribe and stream commands, and zwave_js/backup_nvm. A command
        that sends events after its answer is released once it answered, and
        its events are not returned: inclusion, exclusion and joining keep
        running in the integration, while thread/discover_routers stops and
        finds no routers (otbr/info lists the border routers). Most commands
        need a Home Assistant administrator.

        Examples:
        - ha_manage_radio(radio="zwave")
        - ha_manage_radio(radio="zwave", command="zwave_js/node_status", entity_id="light.porch")
        - ha_manage_radio(radio="zigbee", command="zha/devices/permit", data={"duration": 60})
        - ha_manage_radio(radio="zwave", command="zwave_js/remove_node", data={"entry_id": "<from the listing>"}, confirm=True)
        - ha_manage_radio(radio="thread", command="thread/list_datasets")
        """
        try:
            if command is None:
                return await self._list(radio)
            domain = command.split("/", 1)[0]
            if domain not in _RADIO_DOMAINS[radio]:
                prefixes = ", ".join(f"'{d}/'" for d in _RADIO_DOMAINS[radio])
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        f"{radio} commands start with {prefixes}",
                        context={"radio": radio, "command": command},
                        suggestions=[
                            f"List them with ha_manage_radio(radio='{radio}')"
                        ],
                    )
                )
            if command in _CONFIRM_COMMANDS and not confirm:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        f"{command} is destructive; pass confirm=True to proceed",
                        context={"radio": radio, "command": command},
                        suggestions=[
                            "Re-run with confirm=True once you intend the change"
                        ],
                    )
                )
            payload = dict(data or {})
            # A target already in data wins, so the fallback is not resolved.
            if _DEVICE_FIELD.get(radio) not in payload and (
                target := await self._target(radio, device_id, entity_id)
            ):
                payload.setdefault(*target)
            entry_id = payload.get("entry_id") or await resolve_entry_id(
                self._client, domain
            )
            if entry_id is None:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.SERVICE_CALL_FAILED,
                        f"The {domain} integration has no loaded config entry "
                        "on this Home Assistant",
                        context={"radio": radio, "domain": domain},
                        suggestions=[
                            f"Set up the {domain} integration, or check its "
                            f"entries' state with ha_manage_radio(radio='{radio}')"
                        ],
                    )
                )
            out = await send_ws_command(self._client, entry_id, command, payload)
            if command == "otbr/info":
                out["result"] = _without_thread_credentials(out["result"])
            return {"radio": radio, **out}
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            # exception_to_structured_error owns logging and always raises.
            exception_to_structured_error(
                e, context={"radio": radio, "command": command}
            )
            return None  # unreachable: exception_to_structured_error always raises


def register_radio_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register the radio management tool (auto-discovered by the registry)."""
    register_tool_methods(mcp, RadioTools(client))
