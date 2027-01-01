"""Categorized search transform for ha-mcp.

Extends FastMCP's BM25SearchTransform to provide a unified search tool
with separate call proxies for read, write, and delete operations.
Each proxy carries its own MCP annotations so clients can apply
appropriate permission policies (e.g., auto-approve reads, gate writes).

Tools are categorized by their existing MCP annotations:
- read_only_hint=True → "read" category
- destructive_hint=True with remove/delete in name → "delete" category
- destructive_hint=True (other) → "write" category

A ``manage`` tool combines several operations behind one name, so it is
reachable from every proxy — read-approved calls only on the read proxy,
the whole tool on the write and delete proxies (see ``_admits``) — and
search results point each kind of action at its own proxy. Another write
tool with read actions (``ha_call_assist``) is on the read and write
proxies; a call that turns out to write is refused on the read proxy
(``call_as_read``). In Read Only Mode only the read proxy is listed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.server.context import Context
from ha_mcp._vendor.fastmcp.server.transforms import Transform
from ha_mcp._vendor.fastmcp.server.transforms.search.bm25 import BM25SearchTransform
from ha_mcp._vendor.fastmcp.tools import Tool
from ha_mcp._vendor.mcp.types import ToolAnnotations

from ..errors import TOOL_ERROR_LOG_LEVEL, ErrorCode, create_error_response
from ..instance_identifier import canonical_tool_name, expose_tool_name
from ..mcp_client_context import refresh_client_tool_list
from ..renamed_tools import (
    add_stale_list_warning,
    current_tool_name,
)
from ..server_tool_text import SKILL_TOOL_NAME
from ..tool_catalog import tool_search_active
from ..tools.renamed_tool_middleware import adapt_retired_call
from .compact_params import compact_params, summary
from .write_tool_note import DESKTOP_APPROVAL_NOTE

if TYPE_CHECKING:
    from ha_mcp._vendor.fastmcp.server.transforms import GetToolNext
    from ha_mcp._vendor.fastmcp.utilities.versions import VersionSpec

logger = logging.getLogger(__name__)

# Default HA tools to pin (always visible, bypass search transform).
#
# Most of these are defaults only — users can unpin them via the Tools
# tab in the settings UI, which sets the tool's state to ``"enabled"`` in
# ``tool_config.json``. Server-side, the effective pinned set is computed
# as ``DEFAULT_PINNED_TOOLS`` minus any tool whose saved state is
# ``"enabled"``, plus any user-pinned tools. Tools with no entry in
# ``tool_config.json`` stay pinned by default.
#
# EXCEPTION: tools that are also in settings_ui._tools_meta
# .MANDATORY_TOOLS (ha_search, ha_get_overview, ha_report_issue,
# ha_manage_backup) cannot be unpinned — the settings UI locks their pin
# toggle, so they are always pinned as well as always enabled. This is
# intentional (#2058): mandatory tools must stay discoverable in the
# advertised catalog, not merely callable through the ha_call_*_tool
# proxies, because hiding them can break the workflows they anchor (e.g.
# the backup safety net before config writes). ha_get_skill_guide gets
# the same pin lock while strict best-practices mode is on
# (BPS_MANDATORY_TOOLS, #1886).
#
# Removed in #966 (operational recovery actions, low frequency, low value
# in the default LLM tool surface — still discoverable via tool search):
#   - ``ha_restart``
#   - ``ha_reload_core``
#
# ``ha_config_set_yaml`` and ``ha_manage_custom_tool`` were previously
# pinned here (the latter conditionally in server.py when code mode was
# enabled) so users could gate them via per-tool MCP permission prompts
# even when toolsearch hid the rest of the catalog. The tool security
# policies middleware shipped in #966 now gates those tools at call time
# regardless of catalog visibility, so they no longer need to be pinned
# just to be reachable for gating — keeping them behind the search proxy
# reduces the LLM's tool surface without sacrificing the safety check.
DEFAULT_PINNED_TOOLS: tuple[str, ...] = (
    "ha_manage_backup",
    "ha_get_overview",
    "ha_report_issue",
    "ha_search",
    "ha_config_get_automation",
    "ha_config_set_automation",
    # Skill guide must stay visible when tool search hides the catalog —
    # its description carries the bundled best-practices trigger
    # conditions that the LLM needs to see before writing config.
    SKILL_TOOL_NAME,
)

# Tool name patterns that indicate delete/remove operations
_DELETE_PATTERNS = ("_remove_", "_delete_")

# Ranking is plain English keyword matching (BM25, no stemming, no
# translation), so a query in another language returns nothing (#2576).
SEARCH_QUERY_DESCRIPTION = (
    "English keywords naming the operation, e.g. 'get entity state' or "
    "'create automation'. Translate other languages to English first; "
    "entity, area and device names keep their original spelling."
)

SEARCH_TOOLS_DESCRIPTION = (
    "Exact tool names to return in full (description, input schema, "
    "annotations); pinned tools come back as their stub. 'query' is ignored "
    "when this is given."
)

_TOOL_NOT_FOUND = "Search by English keywords to find the right tool name."

# ``manage`` names one interface that intentionally combines several
# operations (.gemini/styleguide.md, Tool Naming Convention). Such a tool is
# categorised by its annotations like any other, but every call proxy can
# reach it — see ``_admits``.
_MANAGE_PATTERNS = ("_manage_",)

# Capability tier a tool falls into — shared by the call-proxy routing and
# the settings-UI capability badges. See ``categorize_capability``.
Capability = Literal["read", "write", "delete"]

# Every hint is explicit: Home Assistant 2026.10+ reads an omitted
# destructiveHint as true even on a read-only tool.
_PROXY_ANNOTATIONS: dict[Capability, ToolAnnotations] = {
    "read": ToolAnnotations(
        title="Call Read Tool",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
    "write": ToolAnnotations(
        title="Call Write Tool",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    "delete": ToolAnnotations(
        title="Call Delete Tool",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    ),
}
_SEARCH_TOOL_ANNOTATIONS = ToolAnnotations(
    title="Search Tools",
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


class SearchKeywordsTransform(Transform):
    """Adjust BM25 search keywords in tool descriptions.

    Supports two modes per tool:
    - **keywords** (append): Extra keywords appended after the original
      description so BM25 ranks the tool higher for common queries.
    - **overrides** (replace): Completely replaces the description with
      a narrower one so BM25 ranks the tool *lower* for broad queries.

    The original description is preserved unless an override is applied.

    Added to the transform pipeline unconditionally (#940), so ``keywords``
    reach every client whatever its catalog mode; ``overrides`` apply only
    to connections using search mode.
    """

    def __init__(
        self,
        keywords: dict[str, str] | None = None,
        overrides: dict[str, str] | None = None,
    ) -> None:
        """Initialize with optional keyword boosts and description overrides."""
        self._keywords = keywords or {}
        self._overrides = overrides or {}

    def _enrich(self, tool: Tool) -> Tool:
        # Overrides take priority — replace the entire description
        override = self._overrides.get(tool.name)
        if override is not None and tool_search_active():
            return tool.model_copy(update={"description": override})
        # Otherwise append keywords if present
        keywords = self._keywords.get(tool.name)
        if not keywords:
            return tool
        enriched = f"{tool.description}\n\n{keywords}" if tool.description else keywords
        return tool.model_copy(update={"description": enriched})

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [self._enrich(t) for t in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        return self._enrich(tool) if tool else None


# Proxy description suffix (shared across all proxies)
_PROXY_PARAMS_SUFFIX = (
    "Params: name (str) = tool name, arguments (dict) = tool parameters. "
    "These are separate top-level params, not nested.\n"
    "IMPORTANT: Call this tool SEQUENTIALLY, not in parallel with other proxy calls."
)


def _build_proxy_descriptions(search_tool_name: str) -> dict[str, str]:
    """Build proxy descriptions that reference the configured search tool name."""
    return {
        "read": (
            f"Execute a read-only tool discovered via {search_tool_name}. "
            f"Safe — does not modify any data or state.\n"
            f"{_PROXY_PARAMS_SUFFIX}\n"
            f'EXAMPLE: ha_call_read_tool(name="ha_get_history", arguments={{"entity_ids": "light.x", "start_time": "24h"}})'
        ),
        "write": (
            f"Execute a write tool discovered via {search_tool_name}. "
            f"Creates or updates data. Use for any tool that modifies "
            f"state but does not delete/remove resources.\n"
            f"{_PROXY_PARAMS_SUFFIX}\n"
            f'EXAMPLE: ha_call_write_tool(name="ha_set_area_or_floor", arguments={{"kind": "area", "name": "Kitchen"}})\n'
            f"{DESKTOP_APPROVAL_NOTE}"
        ),
        "delete": (
            f"Execute a delete/remove tool discovered via {search_tool_name}. "
            f"Permanently removes data. Use for tools that delete or "
            f"remove resources (areas, automations, devices, etc.).\n"
            f"{_PROXY_PARAMS_SUFFIX}\n"
            f'EXAMPLE: ha_call_delete_tool(name="ha_remove_area_or_floor", arguments={{"kind": "area", "id": "old_area"}})\n'
            f"{DESKTOP_APPROVAL_NOTE}"
        ),
    }


def categorize_capability(
    name: str, *, read_only: bool, destructive: bool
) -> Capability:
    """Categorize a tool as ``read``, ``write``, or ``delete``.

    Derived from the MCP annotations (``readOnlyHint``/``destructiveHint``):
    read-only tools are ``read``; destructive tools whose name matches
    ``_remove_``/``_delete_`` are ``delete``; everything else (including
    non-destructive, non-read-only tools) is ``write`` — ``write`` is the
    fallback bucket, not a subset of the destructive set. Shared by the
    categorized-search call proxies and the settings-UI capability badges so
    the two surfaces always agree on a tool's category.
    """
    if read_only:
        return "read"
    # A tool is 'delete' only if it's destructive AND its name suggests deletion
    if destructive and any(pattern in name for pattern in _DELETE_PATTERNS):
        return "delete"
    return "write"


def _is_manage_tool(name: str) -> bool:
    """Whether *name* follows the ``manage`` convention for a multi-operation tool."""
    return any(pattern in name for pattern in _MANAGE_PATTERNS)


def _is_read_call_on_write_tool(name: str, arguments: dict[str, Any] | None) -> bool:
    """Whether this call on a non-read-category tool is one of its read actions.

    A mixed read/write tool (``ha_manage_backup``, ``ha_manage_updates``,
    ``ha_manage_blueprints``, ...) is categorised ``write`` by its annotations
    and lives in that category set only. But refusing its list/get actions on
    the read proxy would strip real read surface from a client that only holds
    that proxy — for blueprints, folding the old read tool into the merged one
    would otherwise have removed listing entirely (#2329).

    Read-only mode already enumerates, per call, which invocations of such a
    tool are reads (``READ_ONLY_EXEMPT_TOOLS``), and the proxies reuse that
    verdict so the two surfaces cannot disagree about what counts as a read.
    The verdict fails closed: a tool without an exemption entry, or a missing
    or unknown action, is never a read.
    """
    from ..read_only import READ_ONLY_EXEMPT_TOOLS

    exemption = READ_ONLY_EXEMPT_TOOLS.get(name)
    return exemption is not None and exemption.blocked_write(arguments or {}) is None


def _has_read_actions(name: str) -> bool:
    """Whether a write-category tool has read actions the read proxy can approve."""
    from ..read_only import READ_ONLY_EXEMPT_TOOLS

    return name in READ_ONLY_EXEMPT_TOOLS


def _admits(
    transform: CategorizedSearchTransform,
    category: Capability,
    name: str,
    arguments: dict[str, Any] | None,
) -> bool:
    """Whether the *category* proxy may dispatch this call.

    Membership in the category set is the rule. A ``manage`` tool (#2358) is
    the exception: it is reachable from every proxy. The read proxy is the
    one hard boundary — it carries ``readOnlyHint`` — so of any write tool it
    admits only a call the read-only predicate approves. The write and delete
    proxies both carry ``destructiveHint`` and run the whole tool: its delete actions are
    not statically enumerable (``ha_manage_radio`` takes a free-form
    ``command``, ``ha_manage_updates`` a free-form ``action``), so neither
    proxy pretends to carve them out.
    """
    if category == "read":
        return name in transform._read_tools or (
            name in transform._write_tools
            and _is_read_call_on_write_tool(name, arguments)
        )
    if category == "write":
        return name in transform._write_tools
    return name in transform._delete_tools or (
        name in transform._write_tools and _is_manage_tool(name)
    )


def _execute_via(proxy: str, tool_name: str) -> str:
    """Render the call form a search result advertises for *tool_name*."""
    return (
        f'client.{proxy}(name="{tool_name}", arguments={{...}}) '
        f'or {proxy}(name="{tool_name}", arguments={{...}})'
    )


def _read_only_mode() -> bool:
    """Whether Read Only Mode is on — consulted per request, like its filter."""
    from ..read_only import is_read_only

    return is_read_only()


def _advertised_routes(name: str, category: Capability) -> list[Capability]:
    """Proxies a search result points at for *name*, in listing order.

    A manage tool lists every proxy it is reachable through (see
    ``_admits``); the read route exists only when the read-only predicate can
    approve calls to it. Another write tool with read actions is on the read
    and write proxies. In Read Only Mode the destructive proxies are not
    listed, so only the read route remains. The ``["write", "delete"]`` case
    cannot occur in that mode: ``ReadOnlyToolsTransform`` drops every
    non-exempt write tool from the catalog before the search index is built,
    and every exempt tool has read actions.
    """
    if category != "write" or not (_is_manage_tool(name) or _has_read_actions(name)):
        return [category]
    if not _is_manage_tool(name):
        return ["read"] if _read_only_mode() else ["read", "write"]
    if _has_read_actions(name):
        return ["read"] if _read_only_mode() else ["read", "write", "delete"]
    return ["write", "delete"]


def _categorize_tool(tool: Tool) -> Capability:
    """Categorize a Tool as read, write, or delete based on annotations and name."""
    annotations = tool.annotations
    return categorize_capability(
        tool.name,
        read_only=bool(annotations and annotations.read_only_hint),
        destructive=bool(annotations and annotations.destructive_hint),
    )


def _raise_non_object_arguments(value: Any, proxy_name: str, name: str) -> NoReturn:
    """Refuse a proxy ``arguments`` payload that is not an object."""
    raise ToolError(
        json.dumps(
            create_error_response(
                code=ErrorCode.VALIDATION_INVALID_PARAMETER,
                message=(
                    f"'arguments' must be a JSON object (got {type(value).__name__})."
                ),
                suggestions=[
                    "Pass 'arguments' as an object (dict), not a list or scalar.",
                ],
                context={"proxy_used": proxy_name, "tool_name": name},
            )
        ),
        log_level=TOOL_ERROR_LOG_LEVEL,
    )


def _coerce_proxy_arguments(
    arguments: dict[str, Any] | str | None,
    proxy_name: str,
    name: str,
) -> dict[str, Any] | None:
    """Coerce a proxy call's ``arguments`` to a dict, tolerating a JSON string.

    Small models sometimes serialize ``arguments`` before sending. Parse once up
    front so downstream logic can assume a dict (or None).
    """
    if not isinstance(arguments, str):
        return arguments
    try:
        parsed = json.loads(arguments)
    except (json.JSONDecodeError, RecursionError) as e:
        # RecursionError: a string nested past the interpreter's limit is
        # still "not valid JSON" to the caller, not an internal error.
        raise ToolError(
            json.dumps(
                create_error_response(
                    code=ErrorCode.VALIDATION_INVALID_JSON,
                    message=f"'arguments' is a string but not valid JSON: {e}",
                    suggestions=[
                        "Pass 'arguments' as an object, or as valid JSON.",
                    ],
                    context={"proxy_used": proxy_name, "tool_name": name},
                )
            ),
            log_level=TOOL_ERROR_LOG_LEVEL,
        ) from e
    if not isinstance(parsed, dict):
        _raise_non_object_arguments(parsed, proxy_name, name)
    logger.warning(
        "Proxy %s received 'arguments' as a JSON string for tool %s — parsed as fallback",
        proxy_name,
        name,
    )
    return parsed


def _raise_wrong_category_error(
    name: str,
    transform: CategorizedSearchTransform,
    proxy_name: str,
) -> NoReturn:
    """Raise a ToolError naming the correct proxy for *name* (or not-found)."""
    # Provide a helpful error with the correct proxy name.
    # actual_category/correct_proxy are assigned in every branch below that
    # reaches the raise (the else branch raises early), so no initial sentinel
    # value is needed.
    correct_proxy = ""
    if name in transform._read_tools:
        actual_category: Capability = "read"
        correct_proxy = transform._call_read_name
    elif name in transform._write_tools:
        actual_category = "write"
        correct_proxy = transform._call_write_name
    elif name in transform._delete_tools:
        actual_category = "delete"
        correct_proxy = transform._call_delete_name
    else:
        raise ToolError(
            json.dumps(
                create_error_response(
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    message=f"Tool '{name}' not found. Use ha_search_tools to discover available tools.",
                    context={"tool_name": name},
                )
            ),
            log_level=TOOL_ERROR_LOG_LEVEL,
        )
    raise ToolError(
        json.dumps(
            create_error_response(
                code=ErrorCode.VALIDATION_INVALID_PARAMETER,
                message=f"Tool '{name}' is a {actual_category} tool. Use {correct_proxy} instead of {proxy_name}.",
                suggestions=[f"Call {correct_proxy} with the same arguments"],
                context={
                    "tool_name": name,
                    "proxy_used": proxy_name,
                    "correct_proxy": correct_proxy,
                },
            )
        ),
        log_level=TOOL_ERROR_LOG_LEVEL,
    )


class CategorizedSearchTransform(BM25SearchTransform):
    """BM25 search with categorized call proxies.

    Replaces the single ``call_tool`` proxy from BaseSearchTransform with
    three category-specific proxies, each carrying appropriate MCP
    annotations for client-side permission handling.

    The unified ``ha_search_tools`` searches across ALL tools regardless of
    category, pinned ones included (issue #2576: a pinned tool vanishing
    from search reads as "no such capability" to a small model). Hidden
    hits are compact (description, one-line params, proxy hint), and
    ``tools=[...]`` returns their full definitions. Pinned hits are rendered
    as a name-only stub pointing back at the tool list, and never consume
    one of the ``max_results`` slots.
    """

    def __init__(
        self,
        *,
        max_results: int = 5,
        always_visible: list[str] | None = None,
        search_tool_name: str = "ha_search_tools",
        search_tool_description: str | None = None,
        call_read_name: str = "ha_call_read_tool",
        call_write_name: str = "ha_call_write_tool",
        call_delete_name: str = "ha_call_delete_tool",
        enable_code_mode: bool = False,
        get_client: Callable[[], Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            max_results=max_results,
            always_visible=always_visible,
            search_tool_name=search_tool_name,
            # Placeholder call_tool_name — we override transform_tools with
            # categorized proxies so the base class's single call proxy is
            # never surfaced to clients.
            call_tool_name="_base_call_proxy",
            **kwargs,
        )
        self._call_read_name = call_read_name
        self._call_write_name = call_write_name
        self._call_delete_name = call_delete_name
        self._search_tool_description = search_tool_description
        self._proxy_descs = _build_proxy_descriptions(search_tool_name)
        # When code mode is enabled, the proxy must NOT dispatch to pinned
        # tools (specifically ``ha_manage_custom_tool``) — otherwise a
        # sandbox call to ``ha_call_write_tool`` with name=
        # "ha_manage_custom_tool" would launder a recursive invocation
        # past ``_BLOCKED_TOOLS`` inside the sandbox. Default False
        # preserves existing behaviour for installations that aren't
        # running code mode; server.py flips this on when
        # ``settings.enable_code_mode`` is True.
        self._enable_code_mode = enable_code_mode
        # Core judges a name a retired signature carried and the current one
        # drops (``adapt_retired_call``).
        self._get_client = get_client

        # Category caches rebuilt when the catalog hash changes,
        # matching BM25SearchTransform's staleness detection pattern.
        self._read_tools: set[str] = set()
        self._write_tools: set[str] = set()
        self._delete_tools: set[str] = set()
        self._last_catalog_hash: str = ""
        self._cache_lock = asyncio.Lock()

    @staticmethod
    def _canonical_tools(tools: Sequence[Tool]) -> list[Tool]:
        """Catalog tools under canonical names, whatever the outer transform exposed."""
        return [
            tool
            if canonical_tool_name(tool.name) == tool.name
            else tool.model_copy(update={"name": canonical_tool_name(tool.name)})
            for tool in tools
        ]

    async def _get_visible_tools(self, ctx: Context) -> Sequence[Tool]:
        tools = self._canonical_tools(await self.get_tool_catalog(ctx))
        return [tool for tool in tools if tool.name not in self._always_visible]

    @staticmethod
    def _catalog_hash(tools: Sequence[Tool]) -> str:
        """Hash tool names + categories for staleness detection."""
        key = "|".join(sorted(f"{t.name}:{_categorize_tool(t)}" for t in tools))
        return hashlib.sha256(key.encode()).hexdigest()

    async def _rebuild_category_cache(self, ctx: Any) -> None:
        """Rebuild the read/write/delete category sets if catalog changed.

        When ``self._enable_code_mode`` is True, pinned tools are excluded
        from the category sets via ``_get_visible_tools`` (the same
        FastMCP helper that ``BM25SearchTransform`` uses). This prevents
        a sandbox-side recursive invocation laundered as
        ``ha_call_write_tool(name="ha_manage_custom_tool", ...)`` —
        without the filter, the pinned-and-callable
        ``ha_manage_custom_tool`` ends up in ``_write_tools`` and the
        proxy will happily dispatch.
        """
        if self._enable_code_mode:
            catalog = await self._get_visible_tools(ctx)
        else:
            catalog = self._canonical_tools(await self.get_tool_catalog(ctx))
        current_hash = self._catalog_hash(catalog)
        if current_hash == self._last_catalog_hash:
            return
        async with self._cache_lock:
            # Double-check after acquiring lock
            if current_hash == self._last_catalog_hash:
                return
            read: set[str] = set()
            write: set[str] = set()
            delete: set[str] = set()
            for tool in catalog:
                cat = _categorize_tool(tool)
                if cat == "read":
                    read.add(tool.name)
                elif cat == "delete":
                    delete.add(tool.name)
                else:
                    write.add(tool.name)
            self._read_tools = read
            self._write_tools = write
            self._delete_tools = delete
            self._last_catalog_hash = current_hash

    def _make_search_tool(self) -> Tool:
        """Search tool over the whole catalog (pinned tools included)."""
        transform = self

        async def search_tools(
            query: Annotated[str, SEARCH_QUERY_DESCRIPTION] = "",
            tools: Annotated[list[str] | None, SEARCH_TOOLS_DESCRIPTION] = None,
            ctx: Context = None,  # type: ignore[assignment]
        ) -> list[dict[str, Any]]:
            """Search for tools using English keywords.

            Returns compact matches ranked by relevance; pass ``tools`` to
            get the full definitions of named tools.
            """
            catalog = transform._canonical_tools(await transform.get_tool_catalog(ctx))
            if tools:
                return await transform._render_full(catalog, tools, ctx)
            if not query.strip():
                raise ToolError(
                    json.dumps(
                        create_error_response(
                            code=ErrorCode.VALIDATION_INVALID_PARAMETER,
                            message=(
                                "Pass 'query' (English keywords) or 'tools' "
                                "(exact tool names)."
                            ),
                            suggestions=[
                                "ha_search_tools(query='create helper') finds tools.",
                                "ha_search_tools(tools=['<name>']) returns a tool's full schema.",
                            ],
                        )
                    ),
                    log_level=TOOL_ERROR_LOG_LEVEL,
                )
            results = await transform._search(catalog, query)
            return await transform._render_results(results)

        return Tool.from_function(fn=search_tools, name=self._search_tool_name)

    async def _search(self, tools: Sequence[Tool], query: str) -> Sequence[Tool]:
        """Rank ``tools``; pinned hits ride along without using a result slot.

        A pinned tool is kept only when it ranks inside the first
        ``max_results`` of the whole catalog, so a weak match on a stop word
        does not add a stub to every page.
        """
        # The base call (re)builds the index for this catalog; its own top-k
        # is discarded because pinned hits must not crowd out hidden ones.
        await super()._search(tools, query)
        pinned_count = sum(t.name in self._always_visible for t in tools)
        indices = self._index.query(query, self._max_results + pinned_count)
        slots = self._max_results
        results: list[Tool] = []
        tools_by_name = {tool.name: tool for tool in tools}
        for rank, tool in enumerate(
            tools_by_name[self._indexed_names[i]] for i in indices
        ):
            if tool.name in self._always_visible:
                if rank < self._max_results:
                    results.append(tool)
            elif slots:
                results.append(tool)
                slots -= 1
        return results

    def _execute_via_hint(self, tool: Tool) -> str:
        """Call form(s) for *tool* through each proxy ``_advertised_routes`` lists."""
        proxy_map: dict[Capability, str] = {
            "read": self._call_read_name,
            "write": self._call_write_name,
            "delete": self._call_delete_name,
        }
        routes = _advertised_routes(tool.name, _categorize_tool(tool))
        if len(routes) == 1:
            return _execute_via(proxy_map[routes[0]], tool.name)
        hint = "; ".join(
            f"{route} actions: {_execute_via(proxy_map[route], tool.name)}"
            for route in routes
        )
        return hint[:1].upper() + hint[1:]

    @staticmethod
    def _pinned_stub(tool: Tool) -> dict[str, Any]:
        # The client already holds this tool's full definition — repeating a
        # 5-9KB schema here is what overflows small context windows (#2576).
        exposed = expose_tool_name(tool.name)
        return {
            "name": exposed,
            "pinned": True,
            "execute_via": (
                f"{exposed} is already in your tool list — "
                "call it directly with the schema you have; "
                "no search or proxy needed."
            ),
        }

    async def _render_results(self, tools: Sequence[Tool]) -> list[dict[str, Any]]:
        """Serialize search hits as compact entries with ``execute_via`` hints."""
        return [
            self._pinned_stub(tool)
            if tool.name in self._always_visible
            else {
                "name": expose_tool_name(tool.name),
                "description": summary(tool.description) or "",
                "params": compact_params(tool.parameters),
                "execute_via": self._execute_via_hint(tool),
            }
            for tool in tools
        ]

    async def _render_full(
        self, catalog: Sequence[Tool], names: list[str], ctx: Context
    ) -> list[dict[str, Any]]:
        """Full definitions of *names* from *catalog*, in the order given.

        A pinned name gets the stub, an unknown one a not-found entry — or,
        for a write tool Read Only Mode hides, the READ_ONLY_MODE error the
        call proxies give, so the model learns why rather than concluding
        the capability does not exist. When no name resolves the whole call
        is an error.
        """
        by_name = {tool.name: tool for tool in catalog}
        names = [canonical_tool_name(name) for name in names]
        hidden = await self._read_only_hidden(names, by_name, ctx)
        results: list[dict[str, Any]] = []
        found = 0
        for name in names:
            tool = by_name.get(name)
            if tool is None:
                error = (
                    hidden[name]
                    if name in hidden
                    else create_error_response(
                        code=ErrorCode.RESOURCE_NOT_FOUND,
                        message=f"Tool '{name}' not found.",
                        suggestions=[_TOOL_NOT_FOUND],
                        context={"tool_name": name},
                    )
                )
                results.append({"name": name, **error})
                continue
            found += 1
            if tool.name in self._always_visible:
                results.append(self._pinned_stub(tool))
            else:
                data = tool.to_mcp_tool().model_dump(
                    mode="json", exclude_none=True, by_alias=True
                )
                data["name"] = expose_tool_name(tool.name)
                data["execute_via"] = self._execute_via_hint(tool)
                results.append(data)
        if not found:
            if len(results) == 1:
                error = results[0]
            elif all(name in hidden for name in names):
                error = {**hidden[names[0]], "results": results}
            else:
                missing = [name for name in names if name not in hidden]
                message = f"No tool is named {', '.join(missing)}."
                if hidden:
                    message += " Read Only Mode hides the others; see their entries in results."
                error = create_error_response(
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    message=message,
                    suggestions=[_TOOL_NOT_FOUND],
                    context={"results": results},
                )
            raise ToolError(json.dumps(error), log_level=TOOL_ERROR_LOG_LEVEL)
        return results

    @staticmethod
    async def _read_only_hidden(
        names: list[str], visible: dict[str, Tool], ctx: Context
    ) -> dict[str, dict[str, Any]]:
        """READ_ONLY_MODE errors for the *names* Read Only Mode hides."""
        if not _read_only_mode() or all(name in visible for name in names):
            return {}
        from ..read_only import read_only_error_response, read_only_visible

        registered = {
            tool.name: tool for tool in await ctx.fastmcp.local_provider._list_tools()
        }
        return {
            name: read_only_error_response(name)
            for name in names
            if name not in visible
            and name in registered
            and not read_only_visible(registered[name])
        }

    def _make_categorized_proxy(
        self,
        proxy_name: str,
        category: Capability,
        description: str,
    ) -> Tool:
        """Create a call proxy that validates tool category before execution."""
        transform = self

        async def categorized_call(
            name: Annotated[str, "The name of the tool to call"],
            arguments: Annotated[
                dict[str, Any] | str | None, "Arguments to pass to the tool"
            ] = None,
            ctx: Context = None,  # type: ignore[assignment]
        ) -> Any:
            # Rebuild category cache if catalog has changed
            await transform._rebuild_category_cache(ctx)

            # A client working from an older catalog can name a tool that has
            # since been renamed. The category check below reads the live
            # catalog, so it would reject that call before the re-dispatch
            # reaches RenamedToolAliasMiddleware — resolve the name here too,
            # and the alias covers both call shapes.
            requested = name
            canonical = canonical_tool_name(name)
            name = current_tool_name(canonical)
            # The middleware only sees the resolved name on the re-dispatch,
            # so the notice and warning for a retired one are sent here.
            # An instance prefix is not a rename: compare the canonical name.
            renames = [(requested, name)] if name != canonical else []

            # Tolerate `arguments` passed as a JSON string — small models
            # sometimes serialize it before sending. Parse once up front so
            # downstream logic can assume a dict (or None).
            arguments = _coerce_proxy_arguments(arguments, proxy_name, name)

            # Detect and unwrap double-wrapped arguments where the LLM
            # accidentally nested name/arguments inside the arguments param
            # e.g. ha_call_read_tool(name="ha_call_read_tool",
            #   arguments={"name": "actual_tool", "arguments": {...}})
            all_known = (
                transform._read_tools | transform._write_tools | transform._delete_tools
            )
            if (
                arguments
                and isinstance(arguments.get("name"), str)
                and "arguments" in arguments
                and name
                in (
                    transform._call_read_name,
                    transform._call_write_name,
                    transform._call_delete_name,
                )
            ):
                # The envelope carries whatever name the client knows the tool
                # by, and this check reads the live catalog — so resolve the
                # inner name for the same reason the outer one is resolved
                # above, or the alias covers one envelope shape and not the
                # other.
                requested_inner = canonical_tool_name(arguments["name"])
                inner_name = current_tool_name(requested_inner)
                if inner_name in all_known:
                    if inner_name != requested_inner:
                        renames.append((arguments["name"], inner_name))
                    logger.warning(
                        "Detected double-wrapped proxy call for '%s' via %s"
                        " — unwrapping",
                        inner_name,
                        name,
                    )
                    name = inner_name
                    # The nested payload gets the same treatment as the outer
                    # one: a JSON string is parsed, and a scalar or list is
                    # refused with the same structured error rather than
                    # reaching the adapter, whose dict() would raise a bare
                    # ValueError.
                    nested = _coerce_proxy_arguments(
                        arguments.get("arguments"), proxy_name, inner_name
                    )
                    if nested is not None and not isinstance(nested, dict):
                        _raise_non_object_arguments(nested, proxy_name, inner_name)
                    requested, arguments = requested_inner, nested or {}

            if renames:
                await refresh_client_tool_list(ctx)
            # A retired name folded into an action-dispatched tool (#2329)
            # needs the action its old signature never carried, and Core
            # judges a name the current tool drops. When the call was
            # double-wrapped, the outer name is a proxy name, which is never
            # retired, so only the unwrapped name needs adapting.
            arguments = await adapt_retired_call(
                requested, arguments, transform._get_client
            )

            if not _admits(transform, category, name, arguments):
                _raise_wrong_category_error(name, transform, proxy_name)

            call = ctx.fastmcp.call_tool(name, arguments)
            if category == "read" and name in transform._write_tools:
                from ..read_only import call_as_read

                refuse = partial(
                    _raise_wrong_category_error, name, transform, proxy_name
                )
                call = call_as_read(call, refuse)
            result = await call
            if renames:
                add_stale_list_warning(result, renames)
            return result

        return Tool.from_function(
            fn=categorized_call,
            name=proxy_name,
            description=description,
            annotations=_PROXY_ANNOTATIONS[category],
        )

    async def transform_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        """Replace tool listing with search + categorized call proxies.

        Connections using the full catalog get the tools unchanged.
        """
        if not tool_search_active():
            return tools
        pinned = [t for t in tools if t.name in (self._always_visible or [])]

        search_tool = self._make_search_tool()
        # Fixed annotations; override the description if one was configured
        search_tool = search_tool.model_copy(
            update={
                "description": self._search_tool_description or search_tool.description,
                "annotations": _SEARCH_TOOL_ANNOTATIONS,
            }
        )

        call_read = self._make_categorized_proxy(
            proxy_name=self._call_read_name,
            category="read",
            description=self._proxy_descs["read"],
        )

        call_write = self._make_categorized_proxy(
            proxy_name=self._call_write_name,
            category="write",
            description=self._proxy_descs["write"],
        )

        call_delete = self._make_categorized_proxy(
            proxy_name=self._call_delete_name,
            category="delete",
            description=self._proxy_descs["delete"],
        )

        if _read_only_mode():
            # ReadOnlyToolsTransform runs before this one and never sees the
            # proxies synthesised here; with every write blocked at call time
            # the destructive proxies would only advertise dead ends. They
            # stay resolvable by name so a client holding a stale catalog gets
            # the proxy's own structured answer (ReadOnlyMiddleware blocks a
            # write before the proxy is even resolved) rather than a bare
            # not-found that ToolSearchHintMiddleware declines to explain
            # while tool search is on.
            return [*pinned, search_tool, call_read]
        return [*pinned, search_tool, call_read, call_write, call_delete]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        """Resolve tool by name, including categorized proxy tools.

        The parent only handles _search_tool_name and _call_tool_name (unused).
        We must also intercept our three categorized proxy names so they can
        be found when the LLM calls them. On a full-catalog connection the
        synthetic names do not exist.
        """
        if not tool_search_active():
            return await call_next(name, version=version)
        if name == self._call_read_name:
            return self._make_categorized_proxy(
                self._call_read_name,
                "read",
                self._proxy_descs["read"],
            )
        if name == self._call_write_name:
            return self._make_categorized_proxy(
                self._call_write_name,
                "write",
                self._proxy_descs["write"],
            )
        if name == self._call_delete_name:
            return self._make_categorized_proxy(
                self._call_delete_name,
                "delete",
                self._proxy_descs["delete"],
            )
        return await super().get_tool(name, call_next, version=version)
