"""Home Assistant's own system health and repair data for ``ha_get_system_health``.

The baseline is Core's ``system_health/info`` stream in the shape Core serves
it, labelled with Core's ``system_health`` strings; the repair texts are Core's
own ``issues`` strings. The other sections read what the System information
dialog, the Integration startup dialog and the Matter and ZHA panels read.
``read_system_health`` also serves ``ha_report_issue``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
    HomeAssistantError,
)
from .component_advice import component_unusable_warning
from .component_api import UNKNOWN_COMMAND_CODE, get_component_caps
from .flow_translations import configured_language, fetch_flow_strings, flow_text
from .helpers import (
    core_error_message,
    extract_tool_error_message,
    tool_error_ha_code,
)
from .no_component import no_component_only
from .radio_entries import radio_entries

logger = logging.getLogger(__name__)

# Core sets no overall limit on pending system health checks; its reachability
# checks give up after 5 seconds.
HEALTH_DEADLINE_SECONDS = 15.0
MATTER_TOPOLOGY_LIMIT = 50
ZWAVE_NODE_LIMIT = 50
ZHA_SUMMARY_LIMIT = 50
ZHA_FULL_LIMIT = 25
DATABASE_USAGE_LIMIT = 50
# Past the default 30 s for a large database, under a client's own tool timeout.
DATABASE_REFRESH_TIMEOUT_SECONDS = 180.0
SUPERVISOR_ENDPOINTS = {
    "resolution": "/resolution/info",
    "core_stats": "/core/stats",
    "supervisor_stats": "/supervisor/stats",
}


def reraise_if_fatal(exc: BaseException) -> None:
    """Re-raise what must unwind instead of becoming a section error.

    Cancellation and interpreter exit, ``ToolError`` (the MCP ``isError``
    contract), and ``HomeAssistantConnectionError``: once the transport is dead
    the other sections fail too, so the root cause surfaces once (#1624).
    """
    if (
        isinstance(exc, ToolError)
        or not isinstance(exc, Exception)
        or isinstance(exc, HomeAssistantConnectionError)
    ):
        raise exc


async def read_system_health(ws_client: Any) -> dict[str, Any]:
    """The whole ``system_health/info`` subscription, read until ``finish``.

    Core answers with ``initial`` (every domain, each pending check as
    ``{"type": "pending"}``), one ``update`` per finished check, then
    ``finish``. The updates are merged the way the frontend merges them. A check
    still pending at the deadline stays pending, and releasing the subscription
    makes Core cancel it. Raises ``TimeoutError`` when no ``initial`` arrived.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + HEALTH_DEADLINE_SECONDS
    subscription, queue = await ws_client.subscribe_command(
        "system_health/info", _wait_timeout=HEALTH_DEADLINE_SECONDS
    )
    data: dict[str, Any] | None = None
    try:
        while (remaining := deadline - loop.time()) > 0:
            try:
                message = await asyncio.wait_for(queue.get(), timeout=remaining)
            except TimeoutError:
                break
            except asyncio.QueueShutDown as exc:
                raise HomeAssistantConnectionError(
                    "WebSocket closed while reading system_health/info"
                ) from exc
            event = message.get("event") or {}
            if event.get("type") == "finish":
                break
            data = _merge_event(data, event)
    finally:
        await ws_client.release_subscription(subscription)
    if data is None:
        raise TimeoutError("system_health/info sent no data before the deadline")
    return _health_result(data)


def _merge_event(
    data: dict[str, Any] | None, event: dict[str, Any]
) -> dict[str, Any] | None:
    """Apply one stream event to the data read so far (``None``: no ``initial``)."""
    if event.get("type") == "initial":
        return event.get("data") or {}
    if event.get("type") == "update" and data is not None:
        info = data.setdefault(event["domain"], {}).setdefault("info", {})
        info[event["key"]] = (
            event.get("data") if event.get("success") else event.get("error")
        )
    return data


def _health_result(data: dict[str, Any]) -> dict[str, Any]:
    """The baseline result, warning about the checks that are still pending."""
    pending = [
        f"{domain}.{key}"
        for domain, entry in data.items()
        for key, value in (entry.get("info") or {}).items()
        if isinstance(value, dict) and value.get("type") == "pending"
    ]
    result: dict[str, Any] = {
        "success": True,
        "health_info": data,
        "component_count": len(data),
        "message": f"Retrieved health info for {len(data)} components",
    }
    if pending:
        result["warnings"] = [
            f"{len(pending)} system health checks did not finish within "
            f"{HEALTH_DEADLINE_SECONDS:g} seconds and still show as pending: "
            + ", ".join(pending)
        ]
    return result


async def add_repair_texts(client: Any, issues: list[dict[str, Any]]) -> list[str]:
    """Give each issue the ``title`` and ``description`` the Repairs page shows.

    The strings are Core's ``issues`` translations in the configured language,
    at ``component.<domain>.issues.<translation_key or issue_id>``, with the
    issue's placeholders filled. Returns the warnings for strings that could not
    be read.
    """
    if not issues:
        return []
    language, warning = await configured_language(
        client, "repair titles and descriptions"
    )
    warnings = [warning] if warning else []
    domains = sorted({issue["domain"] for issue in issues})
    strings = await fetch_flow_strings(client, domains, "issues", language=language)
    if strings is None:
        return [
            *warnings,
            (
                "Home Assistant's repair strings could not be read, so the repairs "
                "carry no title or description"
            ),
        ]
    untitled = []
    for issue in issues:
        key = f"issues.{issue.get('translation_key') or issue['issue_id']}"
        placeholders = issue.get("translation_placeholders")
        for field in ("title", "description"):
            text = flow_text(strings, issue["domain"], f"{key}.{field}", placeholders)
            if text is not None:
                issue[field] = text
        if "title" not in issue:
            untitled.append(f"{issue['domain']}.{issue['issue_id']}")
    if untitled:
        warnings.append(
            "Home Assistant has no repair strings for these repairs, so they "
            "carry no title: " + ", ".join(untitled)
        )
    return warnings


async def add_repair_data(ws_client: Any, issues: list[dict[str, Any]]) -> list[str]:
    """Give each issue the ``data`` the Repairs page reads with
    ``repairs/get_issue_data``, such as a reauth issue's ``flow_id``.

    Returns a warning naming the issues whose data could not be read.
    """
    replies = await asyncio.gather(
        *(
            ws_client.send_command(
                "repairs/get_issue_data",
                domain=issue["domain"],
                issue_id=issue["issue_id"],
            )
            for issue in issues
        ),
        return_exceptions=True,
    )
    unread = []
    for issue, reply in zip(issues, replies, strict=True):
        if isinstance(reply, BaseException):
            reraise_if_fatal(reply)
            unread.append(f"{issue['domain']}.{issue['issue_id']}: {reply}")
        else:
            issue["data"] = (reply.get("result") or {}).get("issue_data")
    if not unread:
        return []
    return ["The data of these repairs could not be read: " + "; ".join(unread)]


async def add_health_labels(client: Any, result: dict[str, Any]) -> None:
    """Give each domain in ``result["health_info"]`` the ``name`` and key
    ``labels`` the System information dialog shows.

    The name is Core's ``title`` string for the domain and each label is
    Core's ``component.<domain>.system_health.info.<key>`` string, in the
    configured language. Strings that could not be read become warnings in
    ``result``.
    """
    health_info = result["health_info"]
    if not health_info:
        return
    language, warning = await configured_language(client, "system health labels")
    warnings = [warning] if warning else []
    domains = sorted(health_info)
    labels, titles = await asyncio.gather(
        fetch_flow_strings(client, domains, "system_health", language=language),
        fetch_flow_strings(client, domains, "title", language=language),
    )
    if labels is None or titles is None:
        warnings.append(
            "Home Assistant's system health labels could not be read, so the "
            "health info carries raw keys only"
        )
    else:
        for domain, entry in health_info.items():
            if name := flow_text(titles, domain, "title", None):
                entry["name"] = name
            entry_labels = {
                key: text
                for key in entry.get("info") or {}
                if (
                    text := flow_text(labels, domain, f"system_health.info.{key}", None)
                )
            }
            if entry_labels:
                entry["labels"] = entry_labels
    if warnings:
        result.setdefault("warnings", []).extend(warnings)


async def read_integration_startup(ws_client: Any, client: Any) -> dict[str, Any]:
    """Core's ``integration/setup_info``, slowest first, with each integration's
    name, as the Integration startup dialog shows it."""
    try:
        reply = await ws_client.send_command("integration/setup_info")
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        return {"error": f"Integration startup times not available: {exc}"}
    setups = sorted(
        reply.get("result") or [],
        key=lambda setup: setup.get("seconds") or 0,
        reverse=True,
    )
    section: dict[str, Any] = {"integrations": setups, "count": len(setups)}
    if not setups:
        return section
    language, warning = await configured_language(client, "integration names")
    titles = await fetch_flow_strings(
        client, [setup["domain"] for setup in setups], "title", language=language
    )
    if titles is None:
        warning = "Home Assistant's integration names could not be read"
    else:
        for setup in setups:
            if name := flow_text(titles, setup["domain"], "title", None):
                setup["name"] = name
    if warning:
        section["_warnings"] = [warning]
    return section


async def add_database_usage(
    ws_client: Any, result: dict[str, Any], includes: set[str], *, refresh: bool
) -> None:
    """Core's ``recorder/database_usage`` report, which the Storage card reads,
    as ``result["database_usage"]``.

    Without ``refresh`` Core answers the report it cached, ``null`` until it
    has analyzed the database. The entity and statistic rows are capped at
    ``DATABASE_USAGE_LIMIT`` each, largest first, with ``entity_count`` and
    ``statistic_count`` giving the full sizes. A call without the health
    WebSocket, whose sections are already stubbed, gets no section.
    """
    if "database_usage" not in includes or ws_client is None:
        return
    try:
        reply = await ws_client.send_command(
            "recorder/database_usage",
            refresh=refresh,
            # Core answers a refresh only once it has analyzed the database.
            **({"_wait_timeout": DATABASE_REFRESH_TIMEOUT_SECONDS} if refresh else {}),
        )
    except HomeAssistantCommandError as exc:
        result["database_usage"] = {"error": str(exc), "error_code": exc.code}
        return
    except HomeAssistantCommandTimeout as exc:
        result["database_usage"] = {"error": f"No database usage report: {exc}"}
        if refresh:
            # This side stopped waiting; Core's analysis goes on and is cached.
            result.setdefault("warnings", []).append(
                "Home Assistant is still analyzing the database; read "
                "database_usage again without refresh_database_usage for its report"
            )
        return
    usage = reply.get("result")
    if usage is None:
        result["database_usage"] = None
        result.setdefault("warnings", []).append(
            "Home Assistant has no database usage report yet: it keeps one for an "
            "hour after analyzing the database. Pass refresh_database_usage=True "
            "to analyze it now"
        )
        return
    entities = sorted(usage.get("entities") or [], key=lambda row: -row["states"])
    statistics = sorted(
        usage.get("statistics") or [],
        key=lambda row: -(row["statistics"] + row["statistics_short_term"]),
    )
    result["database_usage"] = {
        **usage,
        "entities": entities[:DATABASE_USAGE_LIMIT],
        "statistics": statistics[:DATABASE_USAGE_LIMIT],
        "entity_count": len(entities),
        "statistic_count": len(statistics),
    }
    if max(len(entities), len(statistics)) > DATABASE_USAGE_LIMIT:
        result["database_usage"]["truncated"] = True


async def read_supervisor(client: Any) -> dict[str, Any]:
    """Supervisor's resolution info and the Core and Supervisor container
    stats, which the System information dialog reads on a Supervisor install.

    Core registers its ``supervisor/api`` relay only with its Supervisor
    (hassio) integration: when it answers every read with ``unknown_command``,
    the section is that refusal. Any other failure of that first read is
    left to the reads below, which report each endpoint's failure in place.
    """
    from .app_supervisor_calls import _supervisor_api_call
    from .backup_snapshot import supervisor_refusal

    try:
        refusal = await supervisor_refusal(client, SUPERVISOR_ENDPOINTS["resolution"])
    except ToolError:  # Core refused the read: the reads below report it in place
        refusal = None
    except Exception as exc:  # noqa: BLE001 - as for each read below
        reraise_if_fatal(exc)
        refusal = None
    if refusal is not None:
        return {"error": refusal, "error_code": UNKNOWN_COMMAND_CODE}
    replies = await asyncio.gather(
        *(_supervisor_api_call(client, path) for path in SUPERVISOR_ENDPOINTS.values()),
        return_exceptions=True,
    )
    unknown = [
        reply
        for reply in replies
        if isinstance(reply, ToolError)
        and tool_error_ha_code(reply) == UNKNOWN_COMMAND_CODE
    ]
    if len(unknown) == len(replies):
        return {
            "error": core_error_message(extract_tool_error_message(unknown[0])),
            "error_code": UNKNOWN_COMMAND_CODE,
        }
    section: dict[str, Any] = {}
    for key, reply in zip(SUPERVISOR_ENDPOINTS, replies, strict=True):
        if isinstance(reply, BaseException):
            if not isinstance(reply, ToolError):
                reraise_if_fatal(reply)
            section[key] = {"error": f"Not available: {reply}"}
        else:
            section[key] = reply.get("result")
    return section


async def _first_enabled_entry(
    client: Any, domain: str, section: dict[str, Any]
) -> bool | None:
    """Add the domain's first enabled, non-ignored entry to ``section``.

    Core selects the entry through the component. Return whether the entry is
    loaded, or None when no component answers.
    """
    radio = await radio_entries(client, domain, first_enabled=True)
    if radio is None:
        return None
    if radio.warnings:
        section["_warnings"] = radio.warnings
    if radio.rows:
        section["config_entry"] = radio.rows[0]
    return bool(radio.loaded)


def _refusal(exc: HomeAssistantError) -> dict[str, Any]:
    fields: dict[str, Any] = {"error": str(exc)}
    if isinstance(exc, HomeAssistantCommandError):
        fields.update(exc.refusal_fields())
    return fields


def _matter_topology(graph: dict[str, Any]) -> dict[str, Any]:
    nodes = graph.get("nodes") or []
    connections = graph.get("connections") or []
    topology = {
        **graph,
        "nodes": nodes[:MATTER_TOPOLOGY_LIMIT],
        "connections": connections[:MATTER_TOPOLOGY_LIMIT],
        "node_count": len(nodes),
        "connection_count": len(connections),
    }
    if max(len(nodes), len(connections)) > MATTER_TOPOLOGY_LIMIT:
        topology["truncated"] = True
    return topology


async def read_matter_health(client: Any, ws_client: Any) -> dict[str, Any]:
    """What the Matter panel reads: Core's Matter config entry and its
    ``matter/network_topology``, each as Core serves it.

    Only ``nodes`` and ``connections`` are replaced, each capped at
    ``MATTER_TOPOLOGY_LIMIT``, with ``node_count`` and ``connection_count``
    giving the full sizes.
    """
    section: dict[str, Any] = {}
    loaded = await _first_enabled_entry(client, "matter", section)
    if loaded is None:
        return await _read_matter_network_directly(ws_client)
    if not loaded:
        return section
    try:
        reply = await ws_client.send_command("matter/network_topology")
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        section["topology"] = _refusal(exc)
        return section
    section["topology"] = _matter_topology(reply.get("result") or {})
    return section


@no_component_only
async def _read_matter_network_directly(ws_client: Any) -> dict[str, Any]:
    """The Matter entry from ``config_entries/get`` and its topology."""
    try:
        entries = await ws_client.send_command("config_entries/get", domain="matter")
    except Exception as exc:  # noqa: BLE001
        reraise_if_fatal(exc)
        logger.warning("Failed to fetch Matter network data: %s", exc)
        return {"error": f"Matter integration not available or error: {exc}"}
    entry = next(
        (
            e
            for e in entries.get("result") or []
            if e.get("domain") == "matter"
            and e.get("disabled_by") is None
            and e.get("source") != "ignore"
        ),
        None,
    )
    if entry is None:
        return {"error": "No enabled Matter config entry found"}
    section: dict[str, Any] = {"config_entry": entry}
    if entry.get("state") != "loaded":
        return section
    try:
        reply = await ws_client.send_command("matter/network_topology")
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        section["topology"] = {"error": f"Matter network topology not available: {exc}"}
        return section
    section["topology"] = _matter_topology(reply.get("result") or {})
    return section


def _zwave_status(section: dict[str, Any], status: dict[str, Any]) -> None:
    """Move the nodes out of Core's ``controller`` into a capped list."""
    controller = dict(status.get("controller", {}))
    nodes = controller.pop("nodes", [])
    section["client"] = status.get("client", {})
    section["controller"] = controller
    section["nodes"] = nodes[:ZWAVE_NODE_LIMIT]
    section["count"] = len(section["nodes"])
    section["total_count"] = len(nodes)
    if len(nodes) > ZWAVE_NODE_LIMIT:
        section["truncated"] = True
        section["hint"] = (
            f"Showing {ZWAVE_NODE_LIMIT} of {len(nodes)} nodes. "
            "Use ha_get_device(integration='zwave_js') for full device list."
        )


def _empty_zwave() -> dict[str, Any]:
    return {"client": {}, "controller": {}, "nodes": [], "count": 0, "total_count": 0}


async def read_zwave_health(client: Any, ws_client: Any) -> dict[str, Any]:
    """Core's ``zwave_js/network_status`` for the first enabled entry.

    Core's reply carries the server connection in ``client`` and every node's
    status inside ``controller``; the nodes move out of ``controller`` into the
    capped ``nodes`` list.
    """
    section = _empty_zwave()
    loaded = await _first_enabled_entry(client, "zwave_js", section)
    if loaded is None:
        return await _read_zwave_network_directly(ws_client)
    if not loaded:
        return section
    try:
        reply = await ws_client.send_command(
            "zwave_js/network_status", entry_id=section["config_entry"]["entry_id"]
        )
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        section.update(_refusal(exc))
        return section
    _zwave_status(section, reply.get("result") or {})
    return section


@no_component_only
async def _read_zwave_network_directly(ws_client: Any) -> dict[str, Any]:
    """The Z-Wave JS entry from ``config_entries/get`` and its network status."""
    zwave_network = _empty_zwave()
    try:
        # The HA command is ``config_entries/get`` (underscore); the slash form
        # is rejected as "Unknown command", which the outer except would mask as
        # "Z-Wave JS integration not available".
        entries_result = await ws_client.send_command("config_entries/get")
        zwave_entry_id = None
        if entries_result.get("success"):
            for entry in entries_result.get("result", []):
                if (
                    entry.get("domain") == "zwave_js"
                    and entry.get("disabled_by") is None
                    and entry.get("source") != "ignore"
                ):
                    zwave_entry_id = entry.get("entry_id")
                    break

        if not zwave_entry_id:
            zwave_network["error"] = "No enabled Z-Wave JS config entry found"
            return zwave_network

        network_result = await ws_client.send_command(
            "zwave_js/network_status",
            entry_id=zwave_entry_id,
        )
        if network_result.get("success"):
            _zwave_status(zwave_network, network_result.get("result", {}))
    except Exception as e:  # noqa: BLE001
        reraise_if_fatal(e)
        logger.warning("Failed to fetch Z-Wave network data: %s", e)
        zwave_network["error"] = f"Z-Wave JS integration not available or error: {e}"
    return zwave_network


async def read_zha_network(
    client: Any, ws_client: Any, *, full: bool
) -> dict[str, Any] | None:
    """Read the ZHA panel's entry and devices. None keeps the direct read."""
    section: dict[str, Any] = {"devices": [], "count": 0, "total_count": 0}
    loaded = await _first_enabled_entry(client, "zha", section)
    if loaded is None:
        return None
    if not loaded:
        return section
    try:
        reply = await ws_client.send_command("zha/devices")
    except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
        logger.warning("Failed to fetch ZHA network data: %s", exc)
        section.update(_refusal(exc))
        return section
    devices = reply["result"]
    limit = ZHA_FULL_LIMIT if full else ZHA_SUMMARY_LIMIT
    shown = devices[:limit]
    if not full:
        # Keep every scalar, so fields ZHA adds later reach the summary too. The
        # full view also includes nested data such as signatures and routing tables.
        shown = [
            {k: v for k, v in device.items() if not isinstance(v, (dict, list))}
            for device in shown
        ]
    section.update(devices=shown, count=len(shown), total_count=len(devices))
    if len(devices) > limit:
        section["truncated"] = True
        section["hint"] = (
            f"Showing {limit} of {len(devices)} devices. "
            "Use ha_manage_radio(radio='zigbee', command='zha/devices') "
            "for the full list."
        )
    return section


async def read_zha_health(client: Any, ws_client: Any, *, full: bool) -> dict[str, Any]:
    """The ZHA section: the component's entry-checked read, or the direct one."""
    section = await read_zha_network(client, ws_client, full=full)
    if section is not None:
        return section
    section = await _read_zha_devices_directly(ws_client, full=full)
    section["_warnings"] = [
        component_unusable_warning(
            await get_component_caps(client),
            "ZHA devices are read without checking that ZHA's config entry "
            "is enabled and loaded",
        )
    ]
    return section


@no_component_only
async def _read_zha_devices_directly(ws_client: Any, *, full: bool) -> dict[str, Any]:
    """Fetch ZHA Zigbee network device data."""
    zha_network: dict[str, Any] = {"devices": [], "count": 0, "total_count": 0}
    try:
        zha_result = await ws_client.send_command("zha/devices")
        if zha_result.get("success"):
            raw_devices = zha_result.get("result", [])
            total = len(raw_devices)
            device_limit = ZHA_FULL_LIMIT if full else ZHA_SUMMARY_LIMIT
            truncated = total > device_limit
            capped_devices = raw_devices[:device_limit]
            if full:
                zha_devices = capped_devices
            else:
                zha_devices = [
                    {
                        "ieee": d.get("ieee"),
                        "name": d.get("user_given_name") or d.get("name"),
                        "manufacturer": d.get("manufacturer"),
                        "model": d.get("model"),
                        "lqi": d.get("lqi"),
                        "rssi": d.get("rssi"),
                        "available": d.get("available"),
                    }
                    for d in capped_devices
                ]
            zha_network = {
                "devices": zha_devices,
                "count": len(zha_devices),
                "total_count": total,
            }
            if truncated:
                zha_network["truncated"] = True
                zha_network["hint"] = (
                    f"Showing {device_limit} of {total} devices. "
                    "Use ha_get_device(integration='zha') for full device list."
                )
    except Exception as e:  # noqa: BLE001
        reraise_if_fatal(e)
        logger.warning("Failed to fetch ZHA network data: %s", e)
        zha_network["error"] = f"ZHA integration not available or error: {e}"
    return zha_network


def parse_includes(include: str | None) -> set[str]:
    """Parse the comma-separated include parameter into a set of section names."""
    if not include:
        return set()
    return {s.strip().lower() for s in include.split(",") if s.strip()}


def warn_unknown_includes(result: dict[str, Any], includes: set[str]) -> None:
    """Append a warning to ``result`` for any unrecognized include sections.

    Extracted verbatim from ``ha_get_system_health``.
    """
    VALID_INCLUDES = {
        "repairs",
        "zha_network",
        "zha_network_full",
        "zwave_network",
        "thread_network",
        "matter_network",
        "integration_startup",
        "database_usage",
        "supervisor",
        "config_check",
        "dead_entities",
        "config_flows",
        "config_entry_health",
    }
    unknown = includes - VALID_INCLUDES
    if unknown:
        result.setdefault("warnings", []).append(
            f"Unknown include sections ignored: {', '.join(sorted(unknown))}"
        )
    for section, replacement in (
        ("diagnostics", "ha_get_integration(entry_id=..., include_diagnostics=True)"),
        ("themes", "ha_manage_theme(action='list')"),
    ):
        if section in unknown:
            result["warnings"].append(f"'{section}' moved to {replacement}")


def stub_ws_unavailable(
    result: dict[str, Any],
    includes: set[str],
    ws_backed: set[str],
    *,
    want_repairs: bool,
    want_zha: bool,
    want_zwave: bool,
    want_thread: bool,
    want_matter: bool,
    want_startup: bool,
    want_database_usage: bool,
) -> None:
    """Stub each requested WS-backed section as an error and add a summary
    warning when the health WebSocket is unavailable.

    Extracted verbatim from ``ha_get_system_health``.
    """
    ws_error = "requires the system_health WebSocket, which is unavailable"
    if want_repairs:
        result["repairs"] = {"error": ws_error}
    if want_zha:
        result["zha_network"] = {"error": ws_error}
    if want_zwave:
        result["zwave_network"] = {"error": ws_error}
    if want_thread:
        result["thread_network"] = {"error": ws_error}
    if want_matter:
        result["matter_network"] = {"error": ws_error}
    if want_startup:
        result["integration_startup"] = {"error": ws_error}
    if want_database_usage:
        result["database_usage"] = {"error": ws_error}
    unavailable = sorted(includes & ws_backed)
    if unavailable:
        result.setdefault("warnings", []).append(
            "These sections require the system_health WebSocket, "
            f"which is unavailable: {', '.join(unavailable)}"
        )


async def add_version_notices(client: Any, result: dict[str, Any]) -> None:
    """Surface the MCP server's own update status, and a Home Assistant older
    than this release needs, so the model can relay them in chat.
    ``get_update_field`` is best-effort, thread-offloaded, and never raises
    (omits the field on any hiccup); see ha_mcp.update_check for
    gating/throttle details."""
    from ..core_floor import core_floor_warning_for
    from ..update_check import get_update_field

    mcp_update = await get_update_field()
    if mcp_update is not None:
        result["ha_mcp_update"] = mcp_update
    if warning := await core_floor_warning_for(client):
        result.setdefault("warnings", []).append(warning)
