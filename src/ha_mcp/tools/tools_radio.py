"""Radio management tool: ``ha_manage_radio``.

Sends a radio integration's own WebSocket commands and services: Z-Wave
(``zwave_js``), Zigbee (``zha``), Matter (``matter``) and Thread (``thread``
and ``otbr``), over the integration command bridge that
``ha_set_integration(ws_command=...)`` uses. This tool adds the radio's
listing of commands, services and config entries, and its services.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, NamedTuple

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..errors import ErrorCode, create_error_response
from ..redaction import redaction_enabled
from .coercion import JSON_STRING_COERCION
from .component_config_entries import SCRUB_DEGRADED_WARNING, fetch_config_entries
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_core_refusal,
    raise_tool_error,
    register_tool_methods,
)
from .integration_schema import (
    entry_count,
    options_withheld_warning,
    withhold_component_options,
)
from .integration_ws_commands import list_ws_commands, send_integration_command
from .no_component import no_component_only
from .tool_hints import write_hints
from .util_helpers import router_without_credentials

#: The integrations whose commands each radio sends.
_RADIO_DOMAINS: dict[str, tuple[str, ...]] = {
    "zwave": ("zwave_js",),
    "zigbee": ("zha",),
    "matter": ("matter",),
    "thread": ("thread", "otbr"),
}


async def _ws_read(client: Any, message: dict[str, Any]) -> Any:
    """One registry read over WebSocket; Core's refusal raises."""
    result = await client.send_websocket_message(message)
    if not result.get("success"):
        raise_core_refusal(
            f"{message['type']} failed", result, {"ws_type": message["type"]}
        )
    return result.get("result")


class RadioEntries(NamedTuple):
    """The radio's config entries and any warnings about their options."""

    rows: list[dict[str, Any]]
    warnings: list[str]
    loaded: bool | None


async def radio_entries(
    client: Any, domain: str, *, first_enabled: bool = False
) -> RadioEntries | None:
    """Share the component's Core entry read across radio listing and health.

    Without a component each caller keeps its original WebSocket read.
    """
    read = await fetch_config_entries(
        client, domain=domain, first_enabled=first_enabled
    )
    if read is None:
        return None

    warnings = []
    if read.secret_scrub_degraded and read.rows:
        warnings.append(SCRUB_DEGRADED_WARNING)
    if redaction_enabled():
        withheld = sum(withhold_component_options(row) for row in read.rows)
        if withheld:
            warnings.append(options_withheld_warning(entry_count(withheld)))
    return RadioEntries(read.rows, warnings, read.loaded)


@no_component_only
async def _public_entries(client: Any, domain: str) -> list[dict[str, Any]]:
    """The listing's domain-scoped WebSocket read without the component."""
    rows = await _ws_read(client, {"type": "config_entries/get", "domain": domain})
    return list(rows or [])


class RadioTools:
    """``ha_manage_radio``."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def _list(self, radio: str) -> dict[str, Any]:
        """The radio's commands with Core's request schemas, its services with
        Core's descriptions, and each integration's config entries."""
        out: dict[str, Any] = {
            "success": True,
            "radio": radio,
            "entries": {},
            "commands": {},
            "services": {},
        }
        services = await _ws_read(self._client, {"type": "get_services"}) or {}
        for domain in _RADIO_DOMAINS[radio]:
            entries = await radio_entries(self._client, domain)
            if entries is None:
                out["entries"][domain] = await _public_entries(self._client, domain)
            else:
                out["entries"][domain] = entries.rows
                if entries.warnings:
                    out.setdefault("warnings", []).extend(entries.warnings)
            if domain in services:
                out["services"][domain] = services[domain]
            listing = await list_ws_commands(self._client, domain)
            if listing["status"] == "available":
                out["commands"][domain] = listing["commands"]
                warnings = listing["warnings"]
                if not listing["commands"]:
                    warnings = [f"Core has no {domain}/ commands registered"]
            else:
                warnings = [f"{domain} commands not listed: {listing['reason']}"]
            if warnings:
                out.setdefault("warnings", []).extend(warnings)
        return out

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
                    "'matter/node_diagnostics', 'otbr/info', or its service, "
                    "e.g. 'zwave_js.ping', 'zha.remove'. Omit to list the "
                    "radio's commands with their request schemas, its services "
                    "and its config entries."
                ),
                default=None,
            ),
        ] = None,
        data: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "The command's fields as its schema in the listing names "
                    "them (the target too: device_id for Z-Wave and Matter, "
                    "ieee for Zigbee, entry_id for a controller), or a "
                    "service's service data. A WebSocket command's data may "
                    "not hold 'id', 'type' or keys starting with '_'."
                ),
                default=None,
            ),
        ] = None,
        listen: Annotated[
            float,
            Field(
                description=(
                    "Seconds to keep collecting the command's events after its "
                    "answer: inclusion and exclusion progress, S2 prompts, "
                    "interview and reconfigure outcome, statistics, routers "
                    "found. Events sent before the answer are always returned."
                ),
                default=0,
                ge=0,
                le=600,
            ),
        ] = 0,
        timeout: Annotated[
            float | None,
            Field(
                description=(
                    "Seconds to wait for the answer (default 30). One that "
                    "answers once its work is done (a commissioning, an NVM "
                    "backup or restore) can need minutes; a change with no "
                    "answer in time is reported as unverified."
                ),
                default=None,
                ge=1,
                le=600,
            ),
        ] = None,
        confirm: Annotated[
            bool,
            Field(
                description=(
                    "Must be true for a command or service that removes a "
                    "device from the network, removes a group, link, fabric or "
                    "dataset, writes a Zigbee cluster attribute or sends a "
                    "cluster command, resets or restores a controller, or moves "
                    "the network, e.g. 'zwave_js/remove_node', 'zha.remove', "
                    "'matter/remove_matter_fabric', 'thread/delete_dataset'; "
                    "such a command is refused without it."
                ),
                default=False,
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Manage Z-Wave, Zigbee (ZHA), Matter and Thread through their integrations' own WebSocket commands and services.

        Not for firmware from update entities (ha_manage_updates) or from a
        file: the Z-Wave panel's firmware upload stays in the Home Assistant
        UI. ha_get_device and ha_get_system_health read device and network
        status without managing anything.

        Use it for node status, inclusion and exclusion, S2 key exchange,
        interview and reconfigure, configuration parameters, statistics,
        groups and bindings, cluster reads and writes, commissioning, fabrics,
        network backup and channel, Thread datasets and border routers. A
        slash names a WebSocket command, a dot a service (zwave_js.ping,
        zha.remove). Core validates each call against the command's schema
        and answers with its own error text. The listing needs the ha_mcp_tools
        component for the commands, and also gives each integration's services
        and config entries. Controller commands take the entry_id from the
        listing in data; the tool does not fill it in. ha_get_device gives a
        Zigbee device's ieee.

        Caveats: the command's subscription is closed when the call returns,
        so an inclusion keeps running in the integration, while
        thread/discover_routers stops; a command that still held it gets a
        warning that later events were not collected. S2 inclusion: run
        zwave_js/add_node with listen; the reply says how to answer Core's
        prompts. Most commands need a Home Assistant administrator.

        Examples:
        - ha_manage_radio(radio="zwave")
        - ha_manage_radio(radio="zwave", command="zwave_js/node_status", data={"device_id": "<from ha_get_device>"})
        - ha_manage_radio(radio="zwave", command="zwave_js/add_node", data={"entry_id": "<from the listing>"}, listen=60)
        - ha_manage_radio(radio="zigbee", command="zha.remove", data={"ieee": "00:11:22:33:44:55:66:77"}, confirm=True)
        - ha_manage_radio(radio="thread", command="thread/list_datasets")
        """
        try:
            if command is None:
                return await self._list(radio)
            context = {"radio": radio, "command": command}
            domain = command.split("/" if "/" in command else ".", 1)[0]
            if domain not in _RADIO_DOMAINS[radio]:
                forms = ", ".join(
                    f"'{d}/...', '{d}.<service>'" for d in _RADIO_DOMAINS[radio]
                )
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        f"{radio} takes commands and services of its own "
                        f"integrations: {forms}",
                        context=context,
                        suggestions=[
                            f"List them with ha_manage_radio(radio='{radio}')"
                        ],
                    )
                )
            out = await send_integration_command(
                self._client,
                command,
                data or {},
                listen=listen,
                timeout=timeout,
                confirm=confirm,
                context=context,
                list_suggestion=f"List them with ha_manage_radio(radio='{radio}')",
            )
            if command == "otbr/info" and isinstance(out["result"], dict):
                out["result"] = {
                    router: router_without_credentials(info)
                    for router, info in out["result"].items()
                }
            return {"radio": radio, **out}
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            # exception_to_structured_error owns logging and always raises.
            exception_to_structured_error(
                e, context={"radio": radio, "command": command}
            )
            return None


def register_radio_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register the radio management tool (auto-discovered by the registry)."""
    register_tool_methods(mcp, RadioTools(client))
