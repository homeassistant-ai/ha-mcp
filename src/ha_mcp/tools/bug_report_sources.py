"""Best-effort collectors for ha_report_issue: logs, this instance's own
identifiers, Home Assistant's install facts and the component's version and
entries. None of them raises.

The report has to work whatever state the component is in: what the component
does not serve comes from Core, or the report says why it is missing.
"""

import asyncio
import ipaddress
import logging
import platform
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx

from .._version import is_running_in_addon
from ..client.exceptions import HomeAssistantCommandError, http_failure_status
from ..client.supervisor_client import make_supervisor_httpx_client
from ..client.websocket_client import get_websocket_client
from ..config import get_global_settings
from ..error_wording import COMMAND_FAILED
from ..redaction import scrub_known_secrets
from .bug_report_redaction import KnownIdentifiers, sanitize_log_text
from .bug_report_templates import format_facts
from .coercion import ANSI_ESCAPE_RE
from .core_log_reader import CoreLogWindow, core_api_log_window, core_log_window
from .helpers import extract_tool_error_message
from .system_health_sections import read_system_health

logger = logging.getLogger(__name__)

_COMPONENT = "ha_mcp_tools"

# Max characters to include from addon container logs.
# 3000 chars ≈ 750 LLM tokens — keeps the tool response well below context budgets
# while still capturing enough recent output to diagnose most issues.
_ADDON_LOG_MAX_CHARS = 3000

# Max characters to include from the Home Assistant error log (home-assistant.log).
# Slightly larger than the addon cap: this log carries the highest-value
# diagnostic lines (auth failures, integration tracebacks) and the recent tail
# is where they land. ~5000 chars ≈ 1250 LLM tokens.
_CORE_LOG_MAX_CHARS = 5000

# Log window requested from the install for that tail. Only the last
# _CORE_LOG_MAX_CHARS survive into the report — a few dozen lines of typical
# HA log text — so anything deeper is fetched and then thrown away, which on
# Supervisor-backed installs is exactly the cost that made the unconditional
# 20,000-line fetch hang (#2279). 500 keeps an order of magnitude of headroom
# for short lines.
_CORE_LOG_WINDOW_LINES = 500


def _sanitized_tail(text: str, max_chars: int) -> str:
    """The end of a log, without colour codes and secrets.

    Sanitized before it is cut, so a secret straddling the cut cannot leak.
    """
    sanitized = sanitize_log_text(scrub_known_secrets(ANSI_ESCAPE_RE.sub("", text)))
    if len(sanitized) <= max_chars:
        return sanitized
    return (
        f"[...truncated, showing last {max_chars} of {len(sanitized)} chars...]\n"
        + sanitized[-max_chars:]
    )


async def _fetch_addon_logs() -> str:
    """Fetch ha-mcp addon container logs via the Supervisor REST API.

    Only works when running as a Home Assistant add-on (SUPERVISOR_TOKEN set).
    Uses /addons/self/logs which resolves to the calling addon's own logs via
    the Supervisor's per-addon token binding — no slug interpolation needed.

    Direct httpx against ``http://supervisor`` is the documented add-on access
    pattern: it uses the Supervisor token directly (no extra HA hop) and
    preserves the ``self`` shortcut, which the WebSocket ``supervisor/api``
    proxy used by other tools may not.

    Returns sanitized log text (last _ADDON_LOG_MAX_CHARS chars, with a
    truncation marker prepended when truncation occurs), or the reason when
    Supervisor did not serve it.
    """
    # Redundant with the caller's `install_method == "addon"` gate, but kept
    # as a defensive guard for any direct callers added later.
    if not is_running_in_addon():
        return ""

    try:
        async with make_supervisor_httpx_client(
            timeout=10.0, verify=get_global_settings().verify_ssl
        ) as http_client:
            resp = await http_client.get("/addons/self/logs")
            if resp.status_code != 200:
                return _not_served(
                    "app log", f"HTTP {resp.status_code}", by="Supervisor"
                )

            return _sanitized_tail(resp.text, _ADDON_LOG_MAX_CHARS)
    except httpx.RequestError as e:
        return _not_served("app log", e, by="Supervisor")


async def _fetch_core_error_log(client: Any) -> tuple[str, str | None]:
    """The end of the Home Assistant error log (home-assistant.log).

    Read through the shared component window when available; without a
    component, or when that read fails in any way, from Core's public logging
    APIs, and the text opens with a bracketed notice saying so. When neither
    served it, the text names what each read failed with. The second value is the
    component's error when only Core's own read worked: a missing log file or a
    lost connection fails both, whatever state the component is in.
    """
    failure = None
    # Both broad by design: the bug-report path must stay robust whatever the
    # client raises (auth, role, connection, transport, a command timeout).
    try:
        page = await core_log_window(client, lines=_CORE_LOG_WINDOW_LINES)
    except Exception as e:  # noqa: BLE001
        failure = extract_tool_error_message(str(e)) or type(e).__name__
        try:
            page = await core_api_log_window(
                client,
                _CORE_LOG_WINDOW_LINES,
                0,
                "The ha_mcp_tools component did not serve this log, so it was "
                "read through Home Assistant's API.",
            )
        except Exception as core_error:  # noqa: BLE001
            reasons = dict.fromkeys([str(core_error), failure])
            return _not_served("error log", "; ".join(filter(None, reasons))), None

    return _log_window_text(page), failure


def _log_window_text(page: CoreLogWindow) -> str:
    """The end of a log window, after what its reader says about it."""
    lines = [f"[{page.warning}]"] if page.warning else []
    if page.disabled_reason:
        lines.append(f"[Home Assistant writes no log file: {page.disabled_reason}]")
    lines.append(_sanitized_tail(page.text, _CORE_LOG_MAX_CHARS))
    return "\n".join(filter(None, lines))


def _not_served(log: str, error: object, by: str = "Home Assistant") -> str:
    """Says in the log's place why it is missing, so it does not read as quiet."""
    logger.info("Could not read the %s for the bug report: %s", log, error)
    text = extract_tool_error_message(str(error)) or type(error).__name__
    reason = sanitize_log_text(text)
    return f"[{by} did not serve the {log}: {reason}]"


def _format_log_entry(entry: dict[str, Any]) -> str:
    """One of Core's system log entries, whatever fields Core sends. Texts stay
    unescaped: a traceback has to read as one, and an escaped quote or line
    break would hide a secret from the scrubber."""
    lines = []
    for key, value in entry.items():
        text = "\n".join(map(str, value)) if isinstance(value, list) else value
        lines.append(f"{key}: {text}")
    return "\n".join(lines)


async def _fetch_component_errors(client: Any) -> str:
    """The warnings and errors Core keeps about the component, oldest first.

    ``system_log/list`` needs no component. An entry counts when it names the
    integration anywhere, not by its logger: Core logs an entry that fails at
    startup under ``homeassistant.config_entries`` and a failed import under
    ``homeassistant.setup``, which its own integration filter leaves out.
    """
    try:
        logged = await _ws_result(client, "system_log/list")
        entries = [entry for entry in reversed(logged) if _COMPONENT in str(entry)]
        return _sanitized_tail(
            "\n".join(map(_format_log_entry, entries)), _CORE_LOG_MAX_CHARS
        )
    except Exception as e:  # noqa: BLE001
        return _not_served("system log", e)


async def _fetch_integration_log(client: Any) -> str:
    """The end of the integration's own log, its debug lines included, or why
    the component did not serve it."""
    try:
        page = await core_log_window(
            client, lines=_CORE_LOG_WINDOW_LINES, integration=_COMPONENT
        )
    except Exception as e:  # noqa: BLE001
        return _not_served("integration log", e, by="The component")
    return _log_window_text(page)


async def _fetch_component_log(client: Any) -> str:
    """What Home Assistant logged about the component. Both parts have a cap of
    their own, so debug logging cannot push an error out."""
    parts = await asyncio.gather(
        _fetch_component_errors(client), _fetch_integration_log(client)
    )
    return "\n\n".join(filter(None, parts))


# Fields of Core's system information that describe the person's setup rather
# than the install. Everything else is passed on as Core sends it.
_PERSONAL_HEALTH_FIELDS = frozenset(
    {"user", "config_dir", "timezone", "nameservers", "installed_addons"}
)


def _add_host(host: str, hosts: set[str], addresses: set[str]) -> None:
    # A configured URL may spell the name as an absolute FQDN (trailing dot);
    # logs never do, so the stored name must not carry it.
    host = host.rstrip(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A single-label name (``supervisor`` for the app's proxy URL,
        # ``homeassistant``, ``localhost``) is generic, and redacting it would
        # blank every ordinary use of the word in the logs.
        if "." in host:
            hosts.add(host.lower())
        return
    if not address.is_loopback:
        addresses.add(host.lower())


def _add_url_host(url: Any, hosts: set[str], addresses: set[str]) -> None:
    try:
        host = urlparse(url).hostname if isinstance(url, str) else None
    except ValueError:
        # A malformed URL has no usable host; the report is still built.
        return
    if host:
        _add_host(host, hosts, addresses)


# Each read gets its own short deadline: a silent socket must not add the
# default 30 s command wait, twice, before the report is assembled. The reply
# wait is the command's own; the outer deadline also covers connecting, which
# the pooled client bounds separately at about 20 s.
_READ_TIMEOUT_S = 10.0
IDENTIFIER_READ_DEADLINE_S = 15.0


async def _ws_result(
    client: Any, command: str, expected: frozenset[str] = frozenset(), **fields: Any
) -> Any:
    reply = await client.send_websocket_message(
        {"type": command, "_wait_timeout": _READ_TIMEOUT_S, **fields},
        expected_error_codes=expected,
    )
    if not reply.get("success"):
        raise HomeAssistantCommandError.from_reply(reply)
    return reply.get("result")


def _reason(command: str, error: Exception) -> str:
    """Why a read failed. The error text could carry this instance's hostnames,
    so only Home Assistant's error code, the HTTP status or the exception type
    is named."""
    if status := http_failure_status(error):
        cause = f"HTTP {status}"
    else:
        cause = getattr(error, "code", None) or type(error).__name__
    logger.info("Bug report read failed at %s: %s", command, cause)
    return f"{command}: {cause}"


async def _read_identifiers(
    client: Any, command: str, consume: Callable[[Any], None]
) -> str | None:
    """Run one read and hand its result to ``consume``; a failure becomes the
    reason text for the caller's warning instead of an exception."""
    try:
        consume(
            await asyncio.wait_for(
                _ws_result(client, command), timeout=IDENTIFIER_READ_DEADLINE_S
            )
        )
    except Exception as e:  # noqa: BLE001
        return _reason(command, e)
    return None


async def collect_known_identifiers(
    client: Any,
) -> tuple[KnownIdentifiers, str | None]:
    """Read this instance's URLs and interface addresses for redaction.

    Returns the identifiers and, when a read failed, one warning for the
    caller. The reads are independent and whatever was collected is kept: the
    server's own Home Assistant host needs no read at all, ``network/url``
    answers a non-admin token while ``network`` (``require_admin`` in Core)
    does not, and a transient failure of one read must not drop the other.
    Loopback addresses are left out: they identify nobody.
    """
    hosts: set[str] = set()
    addresses: set[str] = set()
    _add_url_host(client.base_url, hosts, addresses)

    def _urls(urls: Any) -> None:
        for url in urls.values():
            _add_url_host(url, hosts, addresses)

    def _adapters(network: Any) -> None:
        for adapter in network.get("adapters") or []:
            for entry in (adapter.get("ipv4") or []) + (adapter.get("ipv6") or []):
                if entry.get("address"):
                    _add_host(str(entry["address"]), hosts, addresses)

    failures = [
        failure
        for failure in (
            await _read_identifiers(client, "network/url", _urls),
            await _read_identifiers(client, "network", _adapters),
        )
        if failure
    ]
    warning = (
        f"Known-identifier redaction is partial ({'; '.join(failures)}); "
        "review hostnames and addresses by hand."
        if failures
        else None
    )
    return KnownIdentifiers(frozenset(hosts), frozenset(addresses)), warning


async def fetch_system_information(client: Any) -> dict[str, dict[str, Any]] | str:
    """The ``homeassistant`` and ``hassio`` blocks of Core's System information.

    ``hassio`` is missing on an install without a Supervisor. The reason as
    text when the read failed.
    """
    try:
        ws_client = await get_websocket_client(
            url=client.base_url, token=client.token, verify_ssl=client.verify_ssl
        )
        health = (await read_system_health(ws_client))["health_info"]
        return {
            domain: {
                key: value
                for key, value in health[domain]["info"].items()
                if key not in _PERSONAL_HEALTH_FIELDS
            }
            for domain in ("homeassistant", "hassio")
            if domain in health or domain == "homeassistant"
        }
    except Exception as e:  # noqa: BLE001
        return _reason("system_health/info", e)


def describe_install(information: dict[str, dict[str, Any]] | str) -> dict[str, str]:
    """The report's install and Supervisor lines. Call it inside
    ``known_identifiers_scope``: a failed check can carry this instance's URL."""
    if isinstance(information, str):
        unread = f"unknown ({information})"
        return {"ha_install": unread, "supervisor": unread}
    return {
        "ha_install": format_facts(information["homeassistant"]),
        "supervisor": (
            format_facts(information["hassio"])
            if "hassio" in information
            else "none (Home Assistant runs without a Supervisor)"
        ),
    }


async def read_component_version(client: Any) -> str:
    """The version of the component Home Assistant has, from its manifest.
    Core's own answer when it finds none, which covers a missing folder and a
    broken manifest alike."""
    try:
        manifest = await _ws_result(
            client, "manifest/get", frozenset({"not_found"}), integration=_COMPONENT
        )
        return str(manifest["version"])
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == "not_found":
            return sanitize_log_text(str(e).removeprefix(COMMAND_FAILED))
        return f"unknown ({_reason('manifest/get', e)})"


async def read_component_entries(client: Any) -> dict[str, str]:
    """The report's lines about the component's entries and repair issues.

    Core's entry rows do not say which ``ha_mcp_tools`` entry is the server
    entry; the component's "Download diagnostics" file does, and it carries the
    server's own summary and the integration's repair issues. When Core does
    not serve the file, the first line lists Core's rows instead. Entries and
    issues keep every field that has a value, the summary keeps all. Call it
    inside ``known_identifiers_scope``: the lines are sanitized.
    """
    try:
        rows = await _ws_result(client, "config_entries/get", domain=_COMPONENT)
    except Exception as e:  # noqa: BLE001
        return dict.fromkeys(
            ("tools_entry_status", "server_entry_status", "component_repairs"),
            f"unknown ({_reason('config_entries/get', e)})",
        )
    if not rows:
        return {
            "tools_entry_status": "not added",
            "server_entry_status": "not added",
            "component_repairs": "none",
        }
    # Any entry's file describes every entry of the component.
    cause = "the file lists no entries"
    try:
        file = await client._request(
            "GET",
            f"/diagnostics/config_entry/{client.path_segment(rows[0]['entry_id'])}",
            timeout=_READ_TIMEOUT_S,
        )
    except Exception as e:  # noqa: BLE001
        file, cause = None, _reason("diagnostics", e)
    file = file or {}
    summary = file.get("data") or {}
    entries = summary.get("entries")
    if not isinstance(entries, list):
        # The rows once: the pre-filled issue link is cut to fit, and the
        # user's own text goes first.
        return {
            "tools_entry_status": "one of these, the component sent no file to "
            "tell which: " + "; ".join(map(_set_facts, rows)),
            "server_entry_status": "one of the entries above, or not added",
            "component_repairs": f"unknown ({cause})",
        }

    def added(entry_type: str) -> str:
        found = [e for e in entries if e.get("entry_type") == entry_type]
        return "; ".join(f"added ({_set_facts(e)})" for e in found) or "not added"

    server = added("server")
    if summary.get("server"):
        server += f"; {format_facts(summary['server'])}"
    repairs = "; ".join(map(_set_facts, file.get("issues") or []))
    return {
        "tools_entry_status": added("tools"),
        "server_entry_status": server,
        "component_repairs": repairs or "none",
    }


def _set_facts(fields: dict[str, Any]) -> str:
    return format_facts({k: v for k, v in fields.items() if v is not None})


def detect_platform() -> dict[str, str]:
    """Detect platform information."""
    return {
        "os": platform.system(),  # Windows, Darwin, Linux
        "os_release": platform.release(),
        "os_version": platform.version(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
    }


def llm_connection_route(
    marker: str | None, user_agent: str
) -> tuple[str | None, str | None]:
    """Identify the embedded LLM adapter or Core's discovered MCP client (#3210)."""
    setup = "Connect the external client directly to HA-MCP using the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/)."
    if marker == "mcp_server":
        return (
            "Home Assistant built-in MCP server via the LLM API",
            f"This external MCP client is misconfigured. {setup}",
        )
    if marker == "llm_api":
        return "Home Assistant LLM API", None
    # Core's MCP client uses the same User-Agent for an external relay and
    # for a conversation agent. It does not forward the originating platform.
    if user_agent.startswith("HomeAssistant/"):
        return (
            "Home Assistant MCP client integration (likely LLM API, inferred from User-Agent)",
            (
                "If you are using an external MCP client, it is misconfigured. "
                f"{setup} This route is expected for a Home Assistant conversation agent."
            ),
        )
    return None, None
