"""Expose the in-process server's toolset as a Home Assistant LLM API (#1745).

While the in-process server entry is up, the ha-mcp toolset is registered as
one or two LLM APIs (``homeassistant.helpers.llm``). Any Home Assistant
conversation agent — OpenAI, Google, Ollama, Anthropic, or any other — can
then select it in its "Control Home Assistant" option, and the user chats
with the toolset through the surfaces Home Assistant already has: the Assist
chat UI, the companion apps, and voice satellites. No separate chat frontend
is needed.

Two exposure modes (the ``llm_api_exposure`` entry option picks which are
registered; default is tool-search only):

* **tool search** — the agent gets a tiny catalog: the server's pinned tools
  mirrored directly, plus two meta-tools synthesized here: ``ha_search_tools``
  (find tools by task, then fetch one's full schema by name; see
  :mod:`llm_api_search`) and ``ha_call_tool`` (execute a discovered tool). This
  keeps per-turn context small — the shape context-limited models need.
* **full** — every exposed tool is mirrored directly into the agent's tool
  list, one schema each.

**Per-tool exposure is decided by the server, not here.** The server stamps
every ``tools/list`` entry with ``_meta.ha_mcp = {llm_api_exposed, pinned}``
(see ``src/ha_mcp/llm_exposure.py``): user toggles from the settings UI, with
deny-by-default for beta/developer/restart-reload-backup tools. Both modes
filter on the stamp, and the tool-search ``ha_call_tool`` forwarder re-checks
it at call time — a hidden tool is invisible (absent from lists and search
results) and a hallucinated call to one gets a plain unknown-tool error, the
same answer a nonexistent tool gets, so nothing leaks. Globally-disabled
tools never appear in ``tools/list`` at all and the server rejects calling
them by name, and every forwarded call traverses the server's policy /
read-only middleware exactly like any MCP client's call.

The server runs on its own worker thread behind a loopback HTTP listener, and
``ha_mcp`` must never be imported in the HA main process (see
:mod:`embedded_server`), so this module talks real MCP to the server over
loopback streamable HTTP with the Home Assistant image's shared ``mcp`` SDK.
Every SDK import here is lazy and the first one runs on the executor.

The tool list is fetched on every ``async_get_api_instance`` call. Core keeps
the instance for the whole conversation, so a newly exposed or registered tool
shows up in the next conversation. Each tool call opens a short-lived
stateless session (the in-process server serves ``stateless_http=True``) and
checks the tool is still exposed before calling it, so hiding a tool takes
effect on the very next call either way.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import logging
import math
import sys
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING, Any, cast

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm

from .const import (
    DATA_LLM_API_UNSUB,
    DEFAULT_LLM_API_EXPOSURE,
    DOMAIN,
    EXPOSURE_BOTH,
    EXPOSURE_FULL,
    EXPOSURE_TOOL_SEARCH,
    OPT_LLM_API_EXPOSURE,
)
from .llm_api_search import CALL_TOOL_NAME as _CALL_TOOL_NAME
from .llm_api_search import SEARCH_TOOL_NAME as _SEARCH_TOOL_NAME
from .llm_api_search import HaMcpSearchTool
from .llm_tool_exposure import META_PARAMS_KEY, _tool_meta_namespace, partition_tools
from .llm_tool_metadata import (
    declare_metadata,
    forwarded_result,
    tool_hints,
    tool_result,
    tool_title,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.util.json import JsonObjectType
    from mcp import types as mcp_types
    from mcp.client.session import ClientSession

_LOGGER = logging.getLogger(__name__)

# Listing tools is two loopback round-trips (initialize + tools/list); a slow
# answer means the server thread is wedged, not that the network is slow.
LIST_TOOLS_TIMEOUT_SECONDS = 10.0

# Tool calls run real work — WebSocket-verified device control, dashboard
# screenshots, config writes that poll for completion — well beyond the 10s a
# remote-server integration would allow. The conversation agent shows a spinner
# for the duration, so err generous rather than kill a legitimate slow tool.
CALL_TOOL_TIMEOUT_SECONDS = 300.0


def _canonical_assist_name(name: str) -> str:
    """Map an exposed ``ha<digit>_*`` name to the canonical ``ha_*`` name."""
    if (
        len(name) > 4
        and name.startswith("ha")
        and name[2] in "0123456789"
        and name[3] == "_"
    ):
        return f"ha_{name[4:]}"
    return name


def _tool_suffix(name: str) -> str | None:
    """Return the suffix after ``ha_`` or ``ha<digit>_``, else None."""
    if name.startswith("ha_"):
        return name[3:]
    if (
        len(name) > 4
        and name.startswith("ha")
        and name[2] in "0123456789"
        and name[3] == "_"
    ):
        return name[4:]
    return None


def _is_server_search_tool(name: str) -> bool:
    """True for the server's search tool, prefixed or not.

    Assist synthesizes its own ``ha_search_tools``, so the server's copy is
    never mirrored, including when an instance identifier exposes it as
    ``ha<digit>_search_tools``. The call proxies stay reachable: with Tool
    Search on they are Assist's route to tools that are not pinned.
    """
    return _tool_suffix(name) == "search_tools"


def _is_call_proxy(name: str) -> bool:
    """True for a categorized call proxy, prefixed or not."""
    return _tool_suffix(name) in (
        "call_read_tool",
        "call_write_tool",
        "call_delete_tool",
    )


def _dispatched_proxy_target(name: str, arguments: Any) -> str | None:
    """Return the tool a call proxy will dispatch, after nested envelopes.

    The server unwraps ``name``/``arguments`` when a proxy is called with
    another proxy envelope. Exposure has to follow the same unwrap, or a
    hidden target stays reachable one envelope down.
    """
    if not _is_call_proxy(name) or not isinstance(arguments, dict):
        return None
    target = arguments.get("name")
    if not isinstance(target, str) or not target:
        return None
    nested = arguments.get("arguments")
    while (
        _is_call_proxy(target)
        and isinstance(nested, dict)
        and isinstance(nested.get("name"), str)
        and "arguments" in nested
    ):
        target = nested["name"]
        nested = nested.get("arguments")
    return target


def _target_is_exposed(name: str, exposed: set[str]) -> bool:
    """Whether ``name`` matches an exposed tool after canonicalizing both."""
    wanted = _canonical_assist_name(name)
    return any(_canonical_assist_name(item) == wanted for item in exposed)


def _full_catalog_url(server_url: str) -> str:
    """The loopback URL that always lists the full catalog."""
    return f"{server_url.rstrip('/')}/catalog/full"


async def _list_exposed_targets(server_url: str) -> set[str]:
    """Exposed tool names from the full catalog, including unpinned tools."""
    async with (
        asyncio.timeout(LIST_TOOLS_TIMEOUT_SECONDS),
        mcp_session(_full_catalog_url(server_url)) as (session, _init),
    ):
        exposed, _pinned, _stamped = partition_tools((await session.list_tools()).tools)
    return {tool.name for tool in exposed}


@cache
def _schema_converter() -> Callable[[Any], Any]:
    """Resolve the bundled converter that produces Core schemas, off the event loop."""
    legacy = importlib.import_module(
        "custom_components.ha_mcp_tools._bundled.voluptuous_openapi"
    )
    return cast(Callable[[Any], Any], legacy.convert_to_voluptuous)


def reset_schema_converter() -> None:
    """Resolve the converter again on the next conversion; tests use it to
    switch codecs within one process."""
    _schema_converter.cache_clear()


def convert_to_voluptuous(schema: Any) -> vol.Schema:
    """Convert an OpenAPI schema on stable and Probatio-based HA Core."""
    return cast(vol.Schema, _schema_converter()(schema))


# Keywords whose value is a mapping keyed by author-chosen names — property
# names, definition names, regexes — rather than by JSON Schema keywords. A key
# spelled like a bound is one of those names and must not be rewritten.
SCHEMA_MAPS: frozenset[str] = frozenset(
    {
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
        "dependentRequired",
        # Draft-7's predecessor of the two above; still emitted by some servers.
        "dependencies",
    }
)
# Keywords whose value is instance data rather than a subschema. A key spelled
# like a bound inside one of these is a value in someone's default, not a bound.
# ``example`` is OpenAPI's singular spelling of ``examples``.
INSTANCE_VALUES: frozenset[str] = frozenset(
    {"default", "const", "enum", "examples", "example"}
)
# Keywords whose value is neither a subschema nor a map of subschemas.
# OpenAPI's ``discriminator`` holds a ``propertyName`` and a ``mapping`` of
# author-chosen tags to ``$ref`` strings; a tag spelled like a bound is one of
# those names, and its ``$ref`` value would read as a non-numeric bound and be
# dropped, corrupting a valid discriminated union. OpenAPI ``x-`` specification
# extensions carry arbitrary vendor objects the same way and are matched by
# prefix in ``is_opaque_key``.
_OPAQUE_KEYWORDS: frozenset[str] = frozenset({"discriminator"})


def is_opaque_key(key: str) -> bool:
    """True for a keyword whose value must be copied through untouched."""
    return key in _OPAQUE_KEYWORDS or key.startswith("x-")


# Each exclusive keyword, the inclusive twin it folds into, the picker that
# keeps the tighter of the two when both are present, and the step to the
# nearest integer the bound still admits.
EXCLUSIVE_BOUNDS: tuple[
    tuple[str, str, Callable[[Any, Any], Any], Callable[[Any], int]], ...
] = (
    ("exclusiveMinimum", "minimum", max, lambda bound: math.floor(bound) + 1),
    ("exclusiveMaximum", "maximum", min, lambda bound: math.ceil(bound) - 1),
)


@dataclass
class _Rewrite:
    """What one schema normalisation changed, so a caller can log it once.

    The walk is recursive and knows no tool name; collecting here lets the
    entry point say what happened to which tool in a single line, rather than
    once per node or not at all.
    """

    folded: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)


def _to_inclusive_bounds(schema: Any, rewrite: _Rewrite | None = None) -> Any:
    """Return the schema with every exclusive numeric bound made inclusive.

    Home Assistant re-emits the converted schema through Probatio's OpenAPI
    codec, which defaults to OpenAPI 3.0 and writes an exclusive bound the
    Draft-4 way: ``minimum`` beside ``exclusiveMinimum: true``. The Anthropic
    API validates ``input_schema`` as JSON Schema draft 2020-12, where
    ``exclusiveMinimum`` must be a number, and rejects the entire request — so
    one such bound anywhere in the mirrored toolset fails every conversation
    turn, not just calls to the tool carrying it.

    On an integer-only node the fold is exact -- ``exclusiveMinimum: 1``
    becomes ``minimum: 2``, the smallest integer the bound admits. Elsewhere
    the advertised edge widens by one representable point; the server still
    enforces the real bound when the call arrives, so nothing becomes callable
    that was not callable before. A boolean is the Draft-4 flag rather than a
    bound and is dropped outright.
    """
    if isinstance(schema, list):
        return [_to_inclusive_bounds(item, rewrite) for item in schema]
    if not isinstance(schema, dict):
        return schema

    result: dict[str, Any] = {}
    for key, value in schema.items():
        if key in INSTANCE_VALUES or is_opaque_key(key):
            # Copied, not aliased: the result is handed to Core and kept in
            # the search catalog, and neither may reach back into the MCP
            # result object this schema came from.
            result[key] = copy.deepcopy(value)
        elif key in SCHEMA_MAPS and isinstance(value, dict):
            result[key] = {
                name: _to_inclusive_bounds(sub, rewrite) for name, sub in value.items()
            }
        else:
            result[key] = _to_inclusive_bounds(value, rewrite)

    _fold_bounds(result, rewrite)
    return result


def _is_number(value: Any) -> bool:
    """True for a JSON number. bool is an int subclass and is not one."""
    return not isinstance(value, bool) and isinstance(value, int | float)


def _admits_integers_only(node: dict[str, Any]) -> bool:
    """True when the node's declared type accepts integers and nothing wider.

    A union that also admits ``number`` is not tightened: the excluded edge is
    still reachable there as a fraction.
    """
    declared = node.get("type")
    if isinstance(declared, str):
        return declared == "integer"
    if isinstance(declared, list):
        return "integer" in declared and "number" not in declared
    return False


def _fold_bounds(node: dict[str, Any], rewrite: _Rewrite | None = None) -> None:
    """Fold each exclusive keyword into its inclusive twin, in place."""
    for exclusive, inclusive, tighter, to_integer in EXCLUSIVE_BOUNDS:
        if exclusive not in node:
            continue
        bound = node.pop(exclusive)
        if not _is_number(bound):
            # Nothing non-numeric is a readable bound in a subschema slot, and
            # the slot is all this can be: the name maps, the instance-value
            # keywords and the opaque ones above keep foreign data out of
            # reach. Probatio refuses a string, a list and the Draft-4 boolean
            # outright -- costing the whole tool -- and silently retypes a null
            # number param to a string one. Dropping the key repairs all four.
            if rewrite is not None:
                rewrite.dropped.append(exclusive)
            continue
        # On an integer-only node the exact inclusive equivalent exists, so
        # take it: folding ``exclusiveMinimum: 1`` to ``minimum: 1`` would
        # advertise a value the server rejects.
        if _admits_integers_only(node):
            bound = to_integer(bound)
        # ``tighter`` when the schema already carried an inclusive bound, so
        # that bound is never loosened to the exclusive one.
        current = node.get(inclusive)
        node[inclusive] = tighter(current, bound) if _is_number(current) else bound
        if rewrite is not None:
            rewrite.folded.append(exclusive)


def _tally(keywords: list[str]) -> str:
    """Render the rewritten keywords with a count, so two nodes read as two.

    One line per tool keeps the log readable, but a bare set of keyword names
    would make a schema with several malformed bounds indistinguishable from
    one carrying a single bad node -- and the count is the only hint left that
    more than one place needs fixing.
    """
    return ", ".join(
        keyword if seen == 1 else f"{keyword} x{seen}"
        for keyword, seen in sorted(Counter(keywords).items())
    )


def _normalise_schema(schema: Any, tool_name: str) -> Any:
    """Normalise one tool's schema and report, once, what that changed.

    Both publication paths reach the model: the mirrored parameters Core
    converts, and the tool-search catalog, which is returned verbatim and
    passes no converter at all. Both call this, so a tool is normalised once
    per turn and logged once per turn whichever path published it.
    """
    rewrite = _Rewrite()
    result = _to_inclusive_bounds(schema, rewrite)
    if rewrite.dropped:
        _LOGGER.warning(
            "Dropped %s from %s's schema: the value is not a number, so it is "
            "either the Draft-4 boolean flag or malformed, and Home "
            "Assistant's codec answers such a node by refusing the tool or by "
            "retyping the parameter. The server should advertise the bound as "
            "a number, the only form draft 2020-12 permits.",
            _tally(rewrite.dropped),
            tool_name,
        )
    if rewrite.folded:
        _LOGGER.debug(
            "Rewrote %s in %s's schema to the inclusive twin so Home Assistant "
            "does not re-emit it in the Draft-4 form. On a non-integer bound "
            "the advertised edge is now one representable point wider than the "
            "server enforces, so a model passing that edge gets a rejection "
            "that is otherwise unattributable from any log.",
            _tally(rewrite.folded),
            tool_name,
        )
    return result


# Used when the server's initialize result carries no instructions (it always
# should — ha-mcp ships server-level instructions — but never render an empty
# prompt if a build does not).
_FALLBACK_API_PROMPT = (
    "The following tools are provided by the HA-MCP server running inside "
    "Home Assistant. They give full control over this Home Assistant "
    "instance: entities, automations, scripts, dashboards, helpers, and "
    "configuration."
)

_TOOL_SEARCH_PROMPT = (
    "\n\n## Tool Discovery\n"
    "This assistant uses search-based tool discovery: most tools are NOT "
    "listed directly.\n"
    f"1. Call {_SEARCH_TOOL_NAME}(query=...) to find tools for the task; "
    "results are compact: each tool's name, one-line description, and params.\n"
    f"2. Call {_SEARCH_TOOL_NAME}(tools=[...]) for the full description and "
    "input schema of the tool you will call — required before calling: the "
    "compact hit omits usage guidance, nested fields, defaults, and parameter "
    "descriptions.\n"
    f"3. Execute it with {_CALL_TOOL_NAME}(name=..., arguments={{...}}) — "
    "discovered tools are NOT directly callable here.\n"
    "4. The few tools listed directly can be called as usual.\n"
    "Search once per task, not per call — tool names stay valid all "
    "conversation."
)


def _transport_error_leaves() -> tuple[type[BaseException], ...]:
    """Return the non-group exception classes a loopback exchange can raise.

    The SDK loads httpx2 and mcp on the executor. Read the already loaded
    classes here so handling a failure never imports a module on Core's loop.
    """
    errors: list[type[BaseException]] = [TimeoutError, OSError]
    for module_name, attribute in (
        ("httpx2", "HTTPError"),
        ("mcp", "MCPError"),
    ):
        module = sys.modules.get(module_name)
        if module is None:
            continue
        error_class = getattr(module, attribute, None)
        if isinstance(error_class, type) and error_class not in errors:
            errors.append(error_class)
    return tuple(errors)


def _transport_errors() -> tuple[type[BaseException], ...]:
    """Return the ``except`` target for one loopback MCP exchange.

    Evaluated at exception time (an ``except`` expression is), so whichever
    HTTP/MCP module raised is already in ``sys.modules`` for
    :func:`_transport_error_leaves` to find. Includes ExceptionGroup because
    the SDK's anyio task groups wrap in-session failures — but a caught group
    must still pass
    :func:`is_transport_failure` before being mapped to a friendly error,
    or a genuine bug that happened inside the task group would be relabeled
    as a transport failure (review finding).
    """
    return (*_transport_error_leaves(), ExceptionGroup)


def is_transport_failure(err: BaseException) -> bool:
    """Return True when ``err`` is purely a transport failure.

    A group counts only when EVERY leaf (nested groups included) is a
    transport error: a group carrying any non-transport member is a genuine
    bug that must propagate with its loud traceback instead of being
    remapped to a "could not reach the server" message.
    """
    if isinstance(err, ExceptionGroup):
        return all(is_transport_failure(exc) for exc in err.exceptions)
    return isinstance(err, _transport_error_leaves())


def _import_mcp_sdk() -> None:
    """Import lazy LLM dependencies (blocking; run on the executor).

    Raises ImportError when the MCP SDK or Core's schema converter is not
    importable — the caller decides whether that skips registration or
    surfaces as a conversation error.
    """
    importlib.import_module("mcp.client.session")
    importlib.import_module("mcp.client.streamable_http")
    # The SDK imports jsonschema on the first call that validates a tool's
    # output, and that import reads its metaschema files: here, not on the loop.
    importlib.import_module("jsonschema")
    _schema_converter()


async def async_probe_mcp_sdk(hass: HomeAssistant) -> bool:
    """Return True when lazy LLM dependencies import (first import off-loop)."""
    try:
        await hass.async_add_executor_job(_import_mcp_sdk)
    except ImportError as err:
        _LOGGER.warning(
            "A required LLM dependency is not importable (%s); the "
            "conversation-agent LLM API will not be available",
            err,
        )
        return False
    return True


@asynccontextmanager
async def mcp_session(
    url: str,
    *,
    caller_platform: str | None = None,
) -> AsyncIterator[tuple[ClientSession, mcp_types.InitializeResult]]:
    """Open an initialized MCP session against the loopback server.

    The SDK uses the timeout on the client we supply. Give each session
    its own client so Home Assistant's shared five-second read timeout
    cannot cut a slow tool call short. The outer asyncio timeouts still
    bound the entire exchange.

    The URL is always plain HTTP on 127.0.0.1. Skip loading a CA bundle on
    Core's event loop and ignore environment proxies so the secret path
    stays on loopback. The executor probe warms these imports before
    registration.
    """
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {}
    if caller_platform is not None:
        headers["X-HA-MCP-LLM-Caller"] = (
            "mcp_server" if caller_platform == "mcp_server" else "llm_api"
        )
    async with (
        httpx2.AsyncClient(
            headers=headers,
            verify=False,
            trust_env=False,
            timeout=httpx2.Timeout(CALL_TOOL_TIMEOUT_SECONDS),
        ) as http_client,
        streamable_http_client(url=url, http_client=http_client) as (read, write),
        ClientSession(read, write) as session,
    ):
        yield session, await session.initialize()


class HaMcpTool(llm.Tool):
    """One ha-mcp tool, called over loopback MCP."""

    def __init__(
        self,
        name: str,
        description: str | None,
        parameters: vol.Schema,
        server_url: str,
        *,
        title: str | None = None,
        hints: dict[str, Any] | None = None,
        exposed_targets: set[str] | None = None,
    ) -> None:
        """Store the converted schema, the server's metadata and the endpoint."""
        self.name = name
        self.description = description
        self.parameters = parameters
        self._server_url = server_url
        self._exposed_targets = exposed_targets
        declare_metadata(self, title=title, hints=hints)

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Call the tool on the in-process server and return its result."""
        refused = _refuse_hidden_proxy_target(
            self.name, tool_input.tool_args, self._exposed_targets
        )
        if refused is not None:
            return refused
        dumped = await _forward_tool_call(
            hass,
            self._server_url,
            self.name,
            tool_input.tool_args,
            llm_context.platform,
        )
        if dumped is None:
            target = _dispatched_proxy_target(self.name, tool_input.tool_args)
            return _unknown_tool(target or self.name)
        return tool_result(dumped, error=dumped.get("isError") is True)


def _refuse_hidden_proxy_target(
    name: str, arguments: Any, exposed_targets: set[str] | None
) -> llm.ToolResult | None:
    """Unknown-tool when a proxy names a target outside the exposed set."""
    if exposed_targets is None:
        return None
    target = _dispatched_proxy_target(name, arguments)
    if target is None or _target_is_exposed(target, exposed_targets):
        return None
    return _unknown_tool(target)


def _unknown_tool(name: str) -> llm.ToolResult:
    """The answer for a tool that does not exist or is not exposed."""
    return tool_result(
        {
            "error": f"Unknown tool '{name}'.",
            "suggestion": f"Use {_SEARCH_TOOL_NAME} to discover available tools.",
        },
        error=True,
    )


async def _forward_tool_call(
    hass: HomeAssistant,
    server_url: str,
    name: str,
    arguments: dict[str, Any],
    caller_platform: str,
) -> JsonObjectType | None:
    """Forward one tool call over loopback and dump the result for the agent.

    The tool list the agent holds can be a conversation old (Core keeps the
    API instance), so exposure is read again here: None means the
    tool is no longer exposed.
    """
    try:
        async with (
            asyncio.timeout(CALL_TOOL_TIMEOUT_SECONDS),
            mcp_session(server_url, caller_platform=caller_platform) as (
                session,
                _init,
            ),
        ):
            exposed, _pinned, _stamped = partition_tools(
                (await session.list_tools()).tools
            )
            if name not in {tool.name for tool in exposed}:
                return None
            target = _dispatched_proxy_target(name, arguments)
            if target is not None:
                live_targets = await _list_exposed_targets(server_url)
                if not _target_is_exposed(target, live_targets):
                    return None
            result = await session.call_tool(name, arguments)
    except _transport_errors() as err:
        if not is_transport_failure(err):
            raise
        raise HomeAssistantError(
            f"Error calling the HA-MCP tool {name}: {err}"
        ) from err
    # The CallToolResult (content blocks, structuredContent, isError), the
    # shape HA core's mcp integration hands to agents; ha-mcp signals tool
    # failure via isError + structured error JSON, which the agent reads and
    # reacts to like any tool output.
    return forwarded_result(result)


class HaMcpCallTool(llm.Tool):
    """Meta-tool: execute a tool discovered via search (tool-search mode).

    The exposure re-check at call time is the enforcement half of the
    tool-search mode: hiding a tool from search results alone would not stop
    a model that guesses a name. A non-exposed name gets the same
    unknown-tool answer a nonexistent name gets — existence never leaks.
    """

    name = _CALL_TOOL_NAME
    description = (
        "Execute a Home Assistant MCP tool by name with a dictionary of "
        f"arguments. Discover tools and their schemas with {_SEARCH_TOOL_NAME} "
        "first."
    )
    parameters = vol.Schema(
        {
            vol.Required("name"): str,
            vol.Optional("arguments", default=dict): dict,
        }
    )

    def __init__(
        self,
        server_url: str,
        exposed_names: set[str],
        exposed_targets: set[str] | None = None,
    ) -> None:
        """Hold the loopback endpoint and the exposed-name allowlist."""
        self._server_url = server_url
        self._exposed_names = exposed_names
        self._exposed_targets = (
            exposed_names if exposed_targets is None else exposed_targets
        )
        # Dispatches any exposed tool, so no hints: Core's least-safe defaults.
        declare_metadata(self, title="Call HA-MCP Tool", hints=None)

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Forward the call when the target is exposed; unknown-tool otherwise."""
        name = str(tool_input.tool_args.get("name", ""))
        arguments = tool_input.tool_args.get("arguments") or {}
        if name not in self._exposed_names:
            return _unknown_tool(name)
        refused = _refuse_hidden_proxy_target(name, arguments, self._exposed_targets)
        if refused is not None:
            return refused
        dumped = await _forward_tool_call(
            hass, self._server_url, name, arguments, llm_context.platform
        )
        if dumped is None:
            target = _dispatched_proxy_target(name, arguments)
            return _unknown_tool(target or name)
        return tool_result(dumped, error=dumped.get("isError") is True)


@dataclass(kw_only=True)
class HaMcpLlmApi(llm.API):
    """The in-process ha-mcp server's toolset as a Home Assistant LLM API."""

    server_url: str
    # Valid instance modes are only tool_search and full — EXPOSURE_BOTH is
    # an option value that _apis_for_mode expands into two instances and must
    # never reach here. The default is the compact/safe shape, matching the
    # option default (review finding: defaulting to full made an omitted
    # mode maximally exposed).
    mode: str = EXPOSURE_TOOL_SEARCH

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Fetch the current tool list and return an API instance.

        Core asks once per conversation (see the module docstring); the
        server's own initialize ``instructions``
        become the API prompt, so the agent gets the same guidance every MCP
        client gets.
        """
        try:
            async with (
                asyncio.timeout(LIST_TOOLS_TIMEOUT_SECONDS),
                mcp_session(self.server_url) as (
                    session,
                    init_result,
                ),
            ):
                list_result = await session.list_tools()
        except _transport_errors() as err:
            if not is_transport_failure(err):
                raise
            raise HomeAssistantError(
                f"Could not reach the in-process HA-MCP server: {err}"
            ) from err

        exposed, pinned, stamped = partition_tools(list_result.tools)
        # Never mirror or search a server-side tool that shares a synthesized
        # meta-tool's name (the server's own tool-search mode registers an
        # ha_search_tools) — one name, one behavior. The call proxies stay:
        # with Tool Search on they are how Assist reaches unpinned tools.
        exposed = [
            t
            for t in exposed
            if t.name != _CALL_TOOL_NAME and not _is_server_search_tool(t.name)
        ]
        if not stamped:
            _LOGGER.warning(
                "The running server does not stamp LLM-API exposure metadata; "
                "applying the component's built-in conservative deny-list "
                "instead of the per-tool settings."
            )

        # A search-mode list shows the proxies and the pinned tools, not the
        # unpinned catalog. Proxy calls still have to name an exposed target,
        # so read that set from the full catalog when a proxy is reachable.
        exposed_targets = {tool.name for tool in exposed}
        if any(_is_call_proxy(tool.name) for tool in exposed):
            try:
                exposed_targets = await _list_exposed_targets(self.server_url)
            except _transport_errors() as err:
                if not is_transport_failure(err):
                    raise
                raise HomeAssistantError(
                    f"Could not reach the in-process HA-MCP server: {err}"
                ) from err

        prompt = init_result.instructions or _FALLBACK_API_PROMPT
        # full is the explicit opt-in; anything else — including an unknown
        # value — falls through to the compact/safe tool-search shape.
        if self.mode == EXPOSURE_FULL:
            tools = self._build_full_tools(exposed, exposed_targets)
        else:
            tools = self._build_tool_search_tools(exposed, pinned, exposed_targets)
            prompt += _TOOL_SEARCH_PROMPT

        return llm.APIInstance(self, prompt, llm_context, tools)

    def _convert_parameters(self, tool: Any, schema: Any) -> vol.Schema | None:
        """Convert one tool's normalised schema, or None (logged) when it fails.

        The schema is normalised by the caller rather than here, so that a tool
        the catalog also lists is rewritten and logged once rather than twice.
        """
        try:
            return convert_to_voluptuous(schema)
        except Exception:
            # One unconvertible schema must not take down the whole
            # toolset for the conversation — skip that tool, loudly.
            _LOGGER.warning(
                "Skipping tool %s: could not convert its input schema",
                tool.name,
                exc_info=True,
            )
            return None

    def _mirror(
        self,
        tool: Any,
        parameters: vol.Schema,
        exposed_targets: set[str] | None = None,
    ) -> HaMcpTool:
        """Mirror one server tool with its title and safety hints."""
        return HaMcpTool(
            tool.name,
            tool.description,
            parameters,
            self.server_url,
            title=tool_title(tool),
            hints=tool_hints(tool),
            exposed_targets=exposed_targets if _is_call_proxy(tool.name) else None,
        )

    def _build_full_tools(
        self, exposed: list[Any], exposed_targets: set[str]
    ) -> list[llm.Tool]:
        """Mirror every exposed tool directly (full-catalog mode)."""
        tools: list[llm.Tool] = []
        for tool in exposed:
            schema = _normalise_schema(tool.input_schema, tool.name)
            parameters = self._convert_parameters(tool, schema)
            if parameters is None:
                continue
            tools.append(self._mirror(tool, parameters, exposed_targets))
        return tools

    def _build_tool_search_tools(
        self, exposed: list[Any], pinned: set[str], exposed_targets: set[str]
    ) -> list[llm.Tool]:
        """Build the compact catalog: mirrored pinned tools + meta-tools."""
        tools: list[llm.Tool] = []
        exposed_names: set[str] = set()
        mirrored: set[str] = set()
        catalog: list[dict[str, Any]] = []
        for tool in exposed:
            exposed_names.add(tool.name)
            # One normalisation feeds both surfaces, so a search result never
            # shows a bound the mirrored tool does not advertise. Sharing the
            # object rests on the converter not writing into its input. Both
            # backends this component can reach were read for that: every
            # write in voluptuous-openapi 0.4.1's convert_to_voluptuous and in
            # probatio 0.11.4's JSON-Schema codec lands in a dict the
            # converter built itself, and instrumenting probatio's inputs
            # recorded no mutating call at all. A
            # converter that wrote back would corrupt the catalog entry, so
            # re-check this before pointing the component at a third one.
            schema = _normalise_schema(tool.input_schema, tool.name)
            entry = {
                "name": tool.name,
                "description": tool.description or "",
                "input_schema": schema,
            }
            # The server renders the compact params line (#2633); a server
            # that predates the stamp leaves the hit without one.
            params = (_tool_meta_namespace(tool) or {}).get(META_PARAMS_KEY)
            if isinstance(params, str):
                entry["params"] = params
            catalog.append(entry)
            if tool.name in pinned:
                parameters = self._convert_parameters(tool, schema)
                if parameters is not None:
                    tools.append(self._mirror(tool, parameters, exposed_targets))
                    mirrored.add(tool.name)
        # Only a tool actually mirrored is in the agent's list; a pinned one
        # whose schema failed to convert stays a full search entry, reachable
        # through ha_call_tool.
        tools.append(HaMcpSearchTool(catalog, mirrored))
        tools.append(HaMcpCallTool(self.server_url, exposed_names, exposed_targets))
        return tools


def _apis_for_mode(
    hass: HomeAssistant, entry: ConfigEntry, server_url: str, exposure: str
) -> list[HaMcpLlmApi]:
    """Build the API registration set for the configured exposure mode."""
    full = HaMcpLlmApi(
        hass=hass,
        id=f"{DOMAIN}-{entry.entry_id}",
        name=entry.title,
        server_url=server_url,
        mode=EXPOSURE_FULL,
    )
    search = HaMcpLlmApi(
        hass=hass,
        id=f"{DOMAIN}-{entry.entry_id}-toolsearch",
        name=f"{entry.title} (tool search)",
        server_url=server_url,
        mode=EXPOSURE_TOOL_SEARCH,
    )
    if exposure == EXPOSURE_FULL:
        return [full]
    if exposure == EXPOSURE_BOTH:
        return [full, search]
    # Default and explicit tool_search both land here; an unknown stored
    # value degrades to the default rather than failing bring-up.
    return [search]


async def async_register_llm_api(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    port: int,
    secret_path: str,
) -> None:
    """Register the toolset as LLM API(s) per the exposure option (advisory).

    Called from the bring-up success path. Never raises — and that has to be
    literal, not aspirational: any exception escaping here lands in the
    bring-up's outer ``except Exception``, which tears the already-running
    server down and files a "start" repair issue for what is a cosmetic
    failure (review finding). Hence the broad containment: whatever goes
    wrong is logged and the feature is simply absent until the next (re)load.
    Cancellation (a BaseException) still propagates.
    """
    try:
        if not await async_probe_mcp_sdk(hass):
            return

        # Re-registration guard: a bring-up after a teardown that could not
        # run (or a duplicate bring-up) must replace the stale registration,
        # not fail on the duplicate id.
        async_unregister_llm_api(hass)

        exposure = str(
            entry.options.get(OPT_LLM_API_EXPOSURE, DEFAULT_LLM_API_EXPOSURE)
        )
        server_url = f"http://127.0.0.1:{port}{secret_path}"
        unsubs = [
            llm.async_register_api(hass, api)
            for api in _apis_for_mode(hass, entry, server_url, exposure)
        ]
        hass.data.setdefault(DOMAIN, {})[DATA_LLM_API_UNSUB] = unsubs
    except Exception:
        _LOGGER.warning(
            "Could not register the HA-MCP LLM API; conversation agents will "
            "not see the toolset until the entry is reloaded",
            exc_info=True,
        )
        return
    # The embedded e2e (test_llm_api_registered_inside_ha) and the in-HA
    # probe tests (tests/src/e2e/workflows/embedded/test_llm_api_in_ha.py)
    # assert on this
    # message to prove the registration ran inside a real HA — keep the
    # "Registered the HA-MCP toolset as LLM API" prefix stable.
    _LOGGER.info(
        "Registered the HA-MCP toolset as LLM API (%s mode) — select it in a "
        "conversation agent's settings to chat with it (text or voice)",
        exposure,
    )


def async_unregister_llm_api(hass: HomeAssistant) -> None:
    """Unregister the LLM API(s) if registered (idempotent, teardown-safe)."""
    unsubs = hass.data.get(DOMAIN, {}).pop(DATA_LLM_API_UNSUB, None)
    if not unsubs:
        return
    for unsub in unsubs:
        unsub()
