"""
Search and discovery tools for Home Assistant MCP server.

This module provides entity search, system overview, deep search, and state retrieval tools.
"""

from typing import Annotated, Any, Literal

from pydantic import Field

from ha_mcp._vendor.fastmcp import Context
from ha_mcp._vendor.fastmcp.tools import tool

from ..errors import create_validation_error
from ..tool_catalog import tool_search_active
from ..transforms.categorized_search import DEFAULT_PINNED_TOOLS
from .coercion import JSON_STRING_COERCION, parse_string_list_param
from .component_advice import raise_component_unusable
from .component_api import (
    component_supports,
    get_component_caps,
)
from .helpers import (
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
)
from .response_helpers import project_fields
from .search.arguments import _SEARCH_TIMEOUT, _reply_wait, _search_list
from .search.component import ComponentSearchMixin
from .search.entities import (
    _COMPOSED_NAME_FIELD,
    _validate_result_field_names,
)
from .search.notes import _add_search_notes
from .search.overview import (
    OVERVIEW_AVAILABLE_FIELDS,
    OVERVIEW_ENTITY_FIELDS,
    OVERVIEW_INDEPENDENT_FIELDS,
    OverviewMixin,
    _OverviewInputs,
)
from .search.registry_names import search_registry_names
from .search.response import (
    _compute_eligibility,
    _omit_empty_warnings,
    _ResolvedSearch,
    _validate_search_types,
)
from .search.state import StateMixin
from .tool_hints import read_only_hints

_DEFAULT_LIMIT = 10


class SearchTools(ComponentSearchMixin, OverviewMixin, StateMixin):
    """Tool class providing search and entity discovery capabilities."""

    def __init__(self, client: Any, smart_tools: Any) -> None:
        self._client = client
        self._smart_tools = smart_tools

    @tool(
        name="ha_search",
        tags={"Search & Discovery"},
        annotations=read_only_hints("Search", open_world=False),
    )
    @log_tool_usage
    async def ha_search(
        self,
        query: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "What to search for (entity name fragment, free-text "
                    "config term, entity_id). "
                    "Pass the exact entity_id, not a name fragment, when "
                    "checking what a rename or delete would break: that form "
                    "reports the automations, scripts, scenes, groups and "
                    "persons Home Assistant names as referencing it, even when "
                    "their configuration could not be read, and the "
                    "integration entries whose stored settings name it. "
                    "Omit `query` to enumerate by `domain_filter`, "
                    "`area_filter`, and/or `state_filter` alone "
                    "(registry-listing mode); configuration-body search is "
                    "skipped in that mode because there is no term to match "
                    "against."
                ),
            ),
        ] = None,
        domain_filter: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Narrow entity-registry results to a single domain "
                    "(e.g. 'light', 'sensor')."
                ),
            ),
        ] = None,
        area_filter: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Narrow entity-registry results to an area (id, name, or alias), "
                    "or a floor (id, name, or alias), with all its areas. "
                    "Without the ha_mcp_tools component also a "
                    "close spelling, which can match several areas; area_names "
                    "lists them."
                ),
            ),
        ] = None,
        search_types: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Configuration types to include in body search: 'automation', 'script',"
                    " 'scene', 'helper', 'config_entry', 'dashboard'. Explicitly providing this selects "
                    "configuration-only search and skips entities. Omit it for entity "
                    "discovery. Default = automation+script+scene+helper, plus "
                    "config_entry when query is a full entity ID. A config_entry "
                    "result holds the entry's domain, entry ID and title, never its "
                    "settings."
                ),
            ),
        ] = None,
        limit: Annotated[
            int,
            Field(
                default=_DEFAULT_LIMIT,
                ge=1,
                description=("Maximum results per surface (entities, configs)."),
            ),
        ] = _DEFAULT_LIMIT,
        offset: Annotated[
            int,
            Field(
                default=0,
                ge=0,
                description="Number of results to skip for pagination.",
            ),
        ] = 0,
        exact_match: Annotated[
            bool,
            Field(
                default=True,
                description=(
                    "Exact substring matching. Set False for fuzzy matching when the query "
                    "may have typos. No effect when the ha_mcp_tools component serves "
                    "the search: Home Assistant's own searches then match, typos included."
                ),
            ),
        ] = True,
        include_hidden: Annotated[
            bool,
            Field(
                default=True,
                description=(
                    "Include hidden entities in registry results. "
                    "Set False to exclude entirely."
                ),
            ),
        ] = True,
        include_disabled: Annotated[
            bool,
            Field(
                description="Include disabled entity registry entries, even when they have no state. Requires the component."
            ),
        ] = False,
        disabled_by: Annotated[
            str | None,
            Field(
                description="Only disabled entities with this reason, the disabled_by of Home Assistant's entity registry; an unknown reason is refused with Home Assistant's list. Includes disabled entities by itself, applies before the count and the page, and skips configuration search. Requires the component."
            ),
        ] = None,
        device_filter: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                description="Only entities of these device IDs. This and the filters below are those of Settings > Entities: each takes one value or a list, any of which may match. They work like disabled_by, alone or combined, and require the component."
            ),
        ] = None,
        device_class_filter: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(description="Only these device classes."),
        ] = None,
        integration_filter: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(description="Only entities of these integrations, by domain."),
        ] = None,
        label_filter: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(description="Only entities with one of these label IDs."),
        ] = None,
        voice_assistant_filter: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                description="Only entities exposed to one of these assistants, e.g. conversation; an unknown one is refused with the list."
            ),
        ] = None,
        status_filter: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                description="Only entities with one of these statuses, e.g. unavailable or disabled; an unknown one is refused with the list."
            ),
        ] = None,
        registry_type: Annotated[
            str | None,
            Field(
                description="Search names with Home Assistant's own name search (its search__search tool) instead: 'all', or one of the types it takes as `type`; an unknown type is refused with the list. Its answer comes whole under registry_matches, a few matches per type. Where it says to set type and offset, pass registry_type and offset here. With include_disabled, disabled entities and devices are included."
            ),
        ] = None,
        include_config: Annotated[
            bool,
            Field(
                default=False,
                description=(
                    "Include full configuration bodies in body-search results. Otherwise "
                    "summaries only."
                ),
            ),
        ] = False,
        group_by_domain: Annotated[
            bool,
            Field(
                default=False,
                description=(
                    "Group entity-registry results by domain (entity-side only). "
                    "Adds a `by_domain` map to the response."
                ),
            ),
        ] = False,
        per_domain_limit: Annotated[
            int | None,
            Field(
                default=None,
                description=(
                    "When `group_by_domain=True`, cap entity-registry results "
                    "per domain to this number. Ignored otherwise."
                ),
            ),
        ] = None,
        state_filter: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Filter entity-registry results to a specific state "
                    '(e.g. "on", "off", "unavailable"). Case-insensitive. '
                    "Can be used standalone (no query/domain/area) to enumerate "
                    "every entity in that state; entity_total_matches reflects "
                    "the filtered count."
                ),
            ),
        ] = None,
        result_fields: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Project each entity-registry record to only the specified "
                    'keys (e.g. ["entity_id", "state"]). None = full records. '
                    "Base keys: entity_id, friendly_name, domain, state, name, disabled_by on a "
                    "disabled entity, and "
                    "without the ha_mcp_tools component score and match_type. name is the name Home Assistant shows, "
                    "composed from the parent device, device and entity names "
                    "(served by a current ha_mcp_tools component); friendly_name "
                    "is the legacy state attribute and can differ from it. "
                    "Opt-in keys: is_group, member_entity_ids. "
                    "Members are direct (not recursively expanded), "
                    "and omitted if visibility/include_hidden excludes a member. "
                    "Requesting member_entity_ids also retains is_group. "
                    "With the component, also any field of Home Assistant's "
                    "entity registry record except options, such as disabled_by, "
                    "platform, area_id, labels (IDs) or aliases; name keeps the "
                    "meaning above, and a "
                    "field the record lacks is refused by Home Assistant, which "
                    "lists the record's fields and calls the key registry_fields. "
                    "Without the component also area, floor, labels (names, its own "
                    "and its device's) and aliases; an unknown key is rejected."
                ),
            ),
        ] = None,
        fields: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Project the response to the named top-level keys "
                    '(e.g. ["entities", "automations"]); None = full '
                    "response. Diagnostic / pagination keys are always "
                    "retained so projection cannot hide partial / error "
                    "state. Distinct from `result_fields` (which projects "
                    "each entity record's keys). Available keys: success, "
                    "query, entities, automations, scripts, scenes, "
                    "helpers, config_entries, dashboards, search_types, search_type, "
                    "entity_total_matches, config_total_matches, count, "
                    "offset, limit, has_more, next_offset, "
                    "entity_has_more, entity_next_offset, "
                    "config_has_more, config_next_offset, by_domain, "
                    "state_filter_note, area_names, domain_filter, "
                    "area_filter, message, warnings, errors, partial, "
                    "partial_reason."
                ),
            ),
        ] = None,
        config_time_budget: Annotated[
            float | None,
            Field(
                default=None,
                # Inclusive floor, not gt=0. Home Assistant re-emits this
                # schema for a conversation agent through an OpenAPI 3.0
                # codec, which turns an exclusive bound into a form Anthropic
                # rejects as an invalid input_schema — failing every turn, not
                # just calls to this tool. See tests/src/unit/
                # test_tool_schema_exclusive_bounds.py (issue #2361).
                ge=0.001,
                le=300,
                description=(
                    "Per-call override for the per-id config-fetch wall-clock budget "
                    "(seconds). Replaces the per-type HAMCP_*_CONFIG_TIME_BUDGET defaults "
                    "for the automation, script, AND scene branches. Use when a `partial: "
                    "True` response names time-budget skipping. None = use the per-type env"
                    " defaults."
                ),
            ),
        ] = None,
        search_timeout: Annotated[
            int,
            Field(
                ge=1,
                le=300,
                description="Seconds the component gives Home Assistant's frontend code for matching names and applying filters. A run stopped there answers `partial: True`: a name search keeps what Home Assistant's core found, unapplied filters list no entity.",
            ),
        ] = _SEARCH_TIMEOUT,
        reply_timeout: Annotated[
            int | None,
            Field(
                ge=1,
                le=600,
                description="Seconds to wait for the component's whole answer; must exceed search_timeout. Default 30, or search_timeout + 10 when that is longer.",
            ),
        ] = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Search for entities (lights, sensors, switches, climate, etc.) by name, domain, or area — AND inside automation/script/scene/helper/dashboard configurations — in one call.

        Two surfaces run in parallel and return tagged results:
          - **entities**: matching entities. Filter with `domain_filter`/`area_filter`/`state_filter` or
            another entity filter.
          - **automations / scripts / scenes / helpers / config_entries /
            dashboards**: matches *inside* config definitions — triggers,
            actions, sequences, scene entity-sets, helper bodies, dashboard
            cards — and the integration entries whose stored settings name a
            queried entity ID. Driven by `query`; narrow with `search_types`.

        `registry_type` switches to a third mode: Home Assistant's own name
        search, grouped by type. It takes only `query`, `offset`,
        `include_disabled` and the timeouts.

        Use dedicated get/list tools first for a known resource type, including
        ha_config_get_scene for scene listing and content search. Use this for
        broader discovery or deep searches across resource types.

        For control requests with exclusions such as "except", "excluding", or
        "but not", include `is_group` and `member_entity_ids` in `result_fields`.
        Do not control an aggregate whose members include an excluded entity;
        prefer leaf entities when the exception cannot be verified safely.
        A withheld member list still returns is_group=true; absence of
        member_entity_ids must not be interpreted as a leaf entity.

        When NOT to use:
          - To read a known entity_id's state: use `ha_get_state` (cheaper).
          - To inspect one automation/script/scene config by id: use the
            matching `ha_config_get_*`.
          - To list installed Apps (add-ons): use `ha_get_app`.

        Config-body search is skipped when an entity filter signals
        entity-only intent (keeping name lookups off the
        expensive backend); a `warnings[]` entry names the skip. Repeat without
        entity filters to search configuration contents too.

        Caveats:
          - `partial: True` means results are NOT exhaustive — a surface raised,
            or the config-body branch lost data (per-id time budget exhausted,
            an individual fetch failed, or a helper-type list fetch failed).
            Empty buckets with `partial: True` mean "search failed", not "no
            results". The cause is in `partial_reason`, also mirrored into
            `warnings[]` with an "incomplete results: " prefix. Do not treat a
            partial response as complete.
          - `count` is items in this response (post-pagination), not corpus
            totals — use `entity_total_matches` + `config_total_matches`.
          - `limit`/`offset` apply per-surface. Flat `has_more`/`next_offset`
            page the next call (iterate `offset = next_offset`); per-surface
            `entity_*`/`config_*` variants show which surface still has results.

        Examples:
            - Find a light by name: ha_search("kitchen", domain_filter="light")
            - List sensors in an area: ha_search(domain_filter="sensor", area_filter="Living Room")
            - Find lights safely before an "all except one" control request:
              ha_search("living room", domain_filter="light",
              result_fields=["entity_id", "friendly_name", "is_group",
              "member_entity_ids"])
            - Which automations use an entity: ha_search("light.bed_light")
            - All unavailable entities: ha_search(state_filter="unavailable")
            - Anything named "bedroom": ha_search("bedroom", registry_type="all")
        """
        wait = _reply_wait(search_timeout, reply_timeout)
        entity_filters = {
            name: parsed
            for name, value in {
                "device_filter": device_filter,
                "device_class_filter": device_class_filter,
                "integration_filter": integration_filter,
                "label_filter": label_filter,
                "voice_assistant_filter": voice_assistant_filter,
                "status_filter": status_filter,
            }.items()
            if (parsed := _search_list(value, name))
        }
        if registry_type is not None:
            if not query or not query.strip():
                raise_tool_error(
                    create_validation_error(
                        "Registry name search requires a query.", parameter="query"
                    )
                )
            if (
                domain_filter
                or area_filter
                or state_filter
                or search_types is not None
                or fields is not None
                or result_fields is not None
                or disabled_by
                or entity_filters
                or include_config
                or group_by_domain
                or per_domain_limit is not None
                or not exact_match
                or not include_hidden
                or config_time_budget is not None
                or limit != _DEFAULT_LIMIT
            ):
                raise_tool_error(
                    create_validation_error(
                        "Registry name search accepts query, offset, include_disabled and the timeouts.",
                        parameter="registry_type",
                    )
                )
            return await search_registry_names(
                self._client,
                query.strip(),
                registry_type,
                offset,
                include_disabled,
                wait,
            )
        parsed_search_types = _search_list(search_types, "search_types")
        _validate_search_types(parsed_search_types)
        parsed_fields = _search_list(fields, "fields")

        # Validated once the route is known, below (the sub-paths re-parse the
        # same raw value for their own projection).
        parsed_result_fields = _search_list(result_fields, "result_fields")

        # Normalise the caller-input strings once; the eligibility helper
        # below is purely a function of normalized inputs so it stays
        # unit-testable without an MCP fixture.
        query_text = (query or "").strip()
        domain_filter_text = (domain_filter or "").strip()
        area_filter_text = (area_filter or "").strip()
        state_filter_text = (state_filter or "").strip()
        explicit_config_only = parsed_search_types is not None
        registry_eligible, body_eligible, body_skipped_by_intent_gate = (
            _compute_eligibility(
                query_text=query_text,
                domain_filter_text=domain_filter_text,
                area_filter_text=area_filter_text,
                state_filter_text=state_filter_text,
                explicit_config_only=explicit_config_only,
                entity_filters=bool(disabled_by or entity_filters),
            )
        )

        if not registry_eligible and not body_eligible:
            raise_tool_error(
                create_validation_error(
                    "ha_search requires a non-empty query, or one of "
                    "domain_filter / area_filter / state_filter / disabled_by or "
                    "another entity filter to enumerate.",
                    parameter="query",
                )
            )

        caps = await get_component_caps(self._client)
        served = component_supports(caps)
        # With the component, a name ha_search does not know is a registry
        # field the component checks against Core's record.
        _validate_result_field_names(parsed_result_fields, allow_registry_fields=served)
        req = _ResolvedSearch(
            query=query,
            query_text=query_text,
            domain_filter=domain_filter,
            area_filter=area_filter,
            state_filter=state_filter,
            parsed_search_types=parsed_search_types,
            parsed_fields=parsed_fields,
            result_fields=result_fields,
            limit=limit,
            offset=offset,
            exact_match=exact_match,
            include_hidden=include_hidden,
            include_config=include_config,
            group_by_domain=group_by_domain,
            per_domain_limit=per_domain_limit,
            config_time_budget=config_time_budget,
            registry_eligible=registry_eligible,
            body_eligible=body_eligible,
            body_skipped_by_intent_gate=body_skipped_by_intent_gate,
            entry_references=served,
            include_disabled=include_disabled and served,
            # Without entities to filter, a filter is neither applied nor refused.
            entity_filters=entity_filters if registry_eligible else {},
            disabled_by=disabled_by if registry_eligible else None,
            search_timeout=search_timeout,
            reply_timeout=wait,
        )

        component_response: dict[str, Any] | None = None
        component_answered = False
        visibility_warnings: list[str] = []
        if served:
            (
                visibility,
                visibility_warnings,
            ) = await self._resolve_component_search_visibility()
            (
                component_response,
                component_answered,
            ) = await self._ha_search_via_component(req, ctx, visibility=visibility)

        # Without the entity search there is nothing for these to filter.
        unapplied = [*(["disabled_by"] if req.disabled_by else []), *req.entity_filters]
        if unapplied and not component_answered:
            raise_component_unusable(
                caps, f"these filters were not applied: {', '.join(unapplied)}"
            )
        response = (
            component_response
            if component_response is not None
            else await self._legacy_ha_search(req, ctx)
        )
        # A legacy answer loaded the config again and warns for itself.
        if component_answered:
            response.setdefault("warnings", []).extend(visibility_warnings)
        _add_search_notes(
            response,
            req,
            caps,
            component_answered=component_answered,
            name_requested=_COMPOSED_NAME_FIELD in (parsed_result_fields or ()),
            disabled_requested=include_disabled,
        )
        return _omit_empty_warnings(response)

    @tool(
        name="ha_get_overview",
        tags={"Search & Discovery"},
        annotations=read_only_hints("Get System Overview", open_world=True),
    )
    @log_tool_usage
    async def ha_get_overview(
        self,
        detail_level: Annotated[
            Literal["minimal", "standard", "full"],
            Field(
                default="minimal",
                description=(
                    "'minimal': 10 entities/domain, top-5 states; 'standard': 200 "
                    "entities/page, top-10 states (use offset for more); 'full': 200 "
                    "entities/page + entity_id + state + full states."
                ),
            ),
        ] = "minimal",
        domains: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Filter to specific domains (e.g. 'light,sensor' or "
                    "['light','sensor']). None = all domains. "
                    "Does not narrow home_summaries, the system_summary totals "
                    "or service_availability."
                ),
            ),
        ] = None,
        limit: Annotated[
            int | None,
            Field(
                default=None,
                ge=1,
                description=(
                    "Max total entities across all domains (default: unlimited for minimal,"
                    " 200 for standard/full)."
                ),
            ),
        ] = None,
        offset: Annotated[
            int,
            Field(
                default=0,
                ge=0,
                description="Number of entities to skip for pagination",
            ),
        ] = 0,
        max_entities_per_domain: Annotated[
            int | None,
            Field(
                default=None,
                description="Override default entity cap per domain (minimal=10, standard/full=unlimited). 0 = no limit on entities or states. Also caps each home_summaries entry's entity_ids; its count stays complete.",
            ),
        ] = None,
        include_state: Annotated[
            bool | None,
            Field(
                default=None,
                description="Include state field for entities (None = auto based on level). Full defaults to True.",
            ),
        ] = None,
        include_entity_id: Annotated[
            bool | None,
            Field(
                default=None,
                description="Include entity_id field for entities (None = auto based on level). Full defaults to True.",
            ),
        ] = None,
        include_notifications: Annotated[
            bool | None,
            Field(
                default=True,
                description="Include active persistent notifications.",
            ),
        ] = True,
        include_dismissed_repairs: Annotated[
            bool | None,
            Field(
                default=False,
                description=(
                    "Include user-dismissed/ignored repairs. Dismiss or restore "
                    "one with ha_manage_updates(action='ignore_repair' / "
                    "'unignore_repair')."
                ),
            ),
        ] = False,
        fields: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Return only the specified top-level response keys to reduce response "
                    'size (e.g. ["system_info", "domain_stats"]). None = full response. '
                    "Available keys: success, system_summary, domain_stats, area_analysis, "
                    "ai_insights, home_summaries, pagination, partial, warnings, device_types, "
                    "service_availability, system_info, notification_count, notifications, "
                    "repair_count, dismissed_repair_count, repairs, repairs_error, "
                    "tool_discovery, settings_url, settings_url_hint, read_only_mode, "
                    "read_only_mode_hint, ha_mcp_update, mcp_client. Note: ``settings_url`` (stdio "
                    "mode), ``settings_url_hint`` (standalone HTTP/Docker mode), the "
                    "``read_only_mode`` / ``read_only_mode_hint`` pair (only while Read "
                    "Only Mode is on), ``ha_mcp_update`` (when an update check applies),"
                    " ``repairs_error`` (when the repairs read failed and a repairs"
                    " key is asked for)"
                    " and ``mcp_client`` are emitted regardless of ``fields=`` projection."
                    " ``dismissed_repair_count`` is only returned without the HA-MCP "
                    "component; with it, dismissed repairs are not counted and are "
                    "listed only with include_dismissed_repairs=True."
                ),
            ),
        ] = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Get AI-friendly system overview with intelligent categorization.

        Returns comprehensive system information at the requested detail level,
        including Home Assistant base_url, version, location, timezone, entity overview,
        and active persistent notifications (if any). With the HA-MCP component,
        system_info also names the internal and external URL Home Assistant uses
        (internal_url_in_use, external_url_in_use), ai_insights names the domains
        the frontend can toggle and its sensor domains, home_summaries gives,
        for each Home dashboard summary that has entity filters, the count and
        entity_ids of the entities the dashboard selects, whatever their state
        (the summary card counts only some states), and a statistics repair
        carries statistics_issue, the frontend's strings, each an ICU message
        ("text") with the "values" for its placeholders, if any, and its fixes,
        each an ha_manage_logs call.

        Do not use this tool to inspect a known entity or a narrow set of entities.
        Use ha_get_state for one entity, ha_get_entity for registry metadata, or
        ha_search with a domain or area filter. An unprojected overview collects
        system-wide state, service, and registry data and can be expensive on large
        Home Assistant installations.

        Use it for a first picture of the whole home. Domain counts and
        states_summary do not depend on entity pagination.

        Entities are listed by friendly_name, the legacy state attribute. A row
        also carries name where Home Assistant shows a different one, composed
        from the parent device, device and entity names (served by a current
        ha_mcp_tools component).

        Requests whose fields= are composed only of system_info, notification,
        repair, ai_insights, home_summaries or server metadata fields skip the
        unrelated state, service, and registry reads.

        When the ha-mcp settings-UI sidecar is running (stdio mode, e.g. Claude
        Desktop / Claude Code) the response carries ``settings_url``, the local
        URL of the tool-configuration page; in standalone HTTP / Docker modes
        with an HTTP settings prefix it instead carries ``settings_url_hint``,
        saying where the page is mounted and how to construct the full URL. Hand
        whichever is present to the user when they ask how to enable or disable
        tools or change server settings.

        The response also carries ``ha_mcp_update`` ``{current, latest,
        update_available}`` (PyPI for pip/Docker, the Supervisor store for the
        app) — proactively tell the user when ``update_available`` is true.
        If it carries ``python_required``, the release needs that Python: give
        the user ``upgrade_command``.
        Omitted for the ``unknown`` version, when ``HA_MCP_DISABLE_UPDATE_CHECK``
        is set, or when the update check itself failed.

        ``mcp_client`` reports the MCP protocol version, client info and
        client capabilities this call arrived with, for diagnosing
        client-specific behaviour. ``capabilities: null`` means the request
        carried none to read, not that the client declared none.
        """
        # Validate fields= early so a malformed value returns VALIDATION_FAILED
        # with parameter="fields".
        parsed_fields: list[str] | None = None
        if fields is not None:
            try:
                parsed_fields = parse_string_list_param(
                    fields, "fields", allow_csv=True
                )
            except ValueError as exc:
                raise_tool_error(create_validation_error(str(exc), parameter="fields"))

        include_state_bool = include_state
        include_entity_id_bool = include_entity_id
        include_notifications_bool = (
            include_notifications if include_notifications is not None else True
        )
        include_dismissed_repairs_bool = bool(include_dismissed_repairs)

        try:
            parsed_domains = parse_string_list_param(domains, "domains", allow_csv=True)
        except ValueError as exc:
            raise_tool_error(create_validation_error(str(exc), parameter="domains"))

        requested_fields = set(parsed_fields or [])
        recognized_fields = requested_fields & OVERVIEW_INDEPENDENT_FIELDS
        use_independent_collectors = (
            parsed_fields is not None and not requested_fields & OVERVIEW_ENTITY_FIELDS
        )
        if use_independent_collectors:
            result = await self._collect_independent_overview(
                requested_fields=recognized_fields,
                detail_level=detail_level,
                max_entities_per_domain=max_entities_per_domain,
                domains_filter=parsed_domains,
                include_notifications=include_notifications_bool,
                include_dismissed_repairs=include_dismissed_repairs_bool,
            )
        else:
            result = await self._collect_overview(
                _OverviewInputs(
                    detail_level=detail_level,
                    max_entities_per_domain=max_entities_per_domain,
                    include_state=include_state_bool,
                    include_entity_id=include_entity_id_bool,
                    domains_filter=parsed_domains,
                    limit=limit,
                    offset=offset,
                    include_notifications=include_notifications_bool,
                    include_dismissed_repairs=include_dismissed_repairs_bool,
                    requested_fields=(
                        frozenset(requested_fields)
                        if parsed_fields is not None
                        else None
                    ),
                )
            )

        if tool_search_active():
            result["tool_discovery"] = {
                "hint": (
                    "This connection uses search-based tool discovery. "
                    "Use ha_search_tools(query='...') to find tools, "
                    "ha_search_tools(tools=['<name>']) for the full input "
                    "schema of the one you will call, then "
                    "execute the discovered tool directly by name (preferred), "
                    "or via a proxy for permission gating: "
                    "ha_call_read_tool, ha_call_write_tool, or "
                    "ha_call_delete_tool. Each proxy takes name and arguments "
                    "as separate top-level params. Call proxy tools SEQUENTIALLY "
                    "(not in parallel) to avoid cascading cancellations. "
                    "Do NOT assume a capability is unavailable without searching first."
                ),
                "pinned_tools": sorted(
                    [
                        *DEFAULT_PINNED_TOOLS,
                        "ha_search_tools",
                        "ha_call_read_tool",
                        "ha_call_write_tool",
                        "ha_call_delete_tool",
                    ]
                ),
            }

        # Surface the stdio settings UI sidecar URL while a sidecar serves it.
        # Added *after* ``project_fields`` so it survives every ``fields=`` projection
        # (issue #863).
        from ..stdio_settings_sidecar import live_sidecar_url

        projected = project_fields(
            result,
            parsed_fields,
            # A failed repairs read must not pass for "none pending".
            extra_always_keep=frozenset({"repairs_error"}),
            available_fields=OVERVIEW_AVAILABLE_FIELDS,
        )
        sidecar_url = live_sidecar_url()
        if sidecar_url:
            projected["settings_url"] = sidecar_url
        else:
            # No stdio sidecar URL file. In standalone HTTP / Docker modes hint at
            # the page (and startup-log URL) instead of guessing a wrong absolute URL
            # when bound to 0.0.0.0 (issue #1458).
            from ..settings_ui import get_http_settings_prefix

            http_prefix = get_http_settings_prefix()
            if http_prefix:
                settings_path = f"{http_prefix.rstrip('/')}/settings"
                projected["settings_url_hint"] = (
                    "The settings page (enable/disable/pin tools, feature "
                    "flags, advanced settings, backups, tool-approval) is "
                    f"served at '{settings_path}' on this MCP server. Find the "
                    "full URL in the ha-mcp startup logs. For a direct connection, "
                    "use the MCP endpoint's scheme, host, and port with this "
                    "settings path (replace the endpoint path rather than "
                    "appending to it)."
                )

        # Surface Read Only Mode after projection so the flag survives any
        # fields= filter.
        from ..read_only import is_read_only, read_only_remedy_hint

        if is_read_only():
            projected["read_only_mode"] = True
            projected["read_only_mode_hint"] = (
                "Read Only Mode is ON: write-capable tools are disabled and "
                "all write or destructive operations are blocked "
                "server-side. You can search, read, and analyze freely. "
                f"{read_only_remedy_hint()}"
            )

        # Surface the MCP server's own update status after projection.
        from ..update_check import get_update_field

        mcp_update = await get_update_field()
        if mcp_update is not None:
            projected["ha_mcp_update"] = mcp_update

        from ..mcp_client_context import describe_mcp_client

        projected["mcp_client"] = describe_mcp_client(ctx)
        return projected

    @tool(
        name="ha_get_state",
        tags={"Search & Discovery"},
        annotations=read_only_hints("Get Entity State", open_world=False),
    )
    @log_tool_usage
    async def ha_get_state(
        self,
        entity_id: Annotated[
            str | list[str],
            JSON_STRING_COERCION,
            Field(
                description="Entity ID or list of entity IDs to retrieve state for "
                "(e.g., 'light.kitchen' or ['light.kitchen', 'sensor.temperature'])"
            ),
        ],
        fields: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Return only the specified top-level entity record keys to reduce "
                    'response size (e.g. ["state", "attributes"]). None = full entity '
                    "record. Available keys: entity_id, state, attributes, last_changed, "
                    "last_reported, last_updated, context."
                ),
            ),
        ] = None,
        attribute_keys: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "Return only the specified keys from each entity's attributes dict "
                    '(e.g. ["brightness", "color_temp_kelvin"] for lights). None = full '
                    "attributes. Unknown keys are silently dropped."
                ),
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Get current status, state, and attributes of one or more entities (lights, switches, sensors, climate, covers, locks, fans, etc.).

        Pass a string entity_id for one entity, or a list (max 100, duplicates
        deduplicated) for several, fetched in parallel. A bulk call returns
        success=True if at least one state was retrieved; check 'error_count'
        for failed lookups.

        `fields=` projects the per-entity record keys, NOT the outer bulk
        response wrapper: in single-entity mode it filters the returned record;
        in bulk mode it filters each record inside `states[entity_id]` while
        outer keys (`success`, `count`, `states`, `errors`, ...) are always
        preserved. `attribute_keys=` further narrows the `attributes` sub-dict
        and is only applied when `"attributes"` is in `fields=` (or
        `fields=None`); otherwise it is a no-op and a `warnings` list is emitted
        at the top level of the result (sibling of `data`/`metadata`), outside
        the projected record(s), so `fields=["state"]` still returns a record
        with only `state`.

        EXAMPLES:
        - Single: ha_get_state("light.kitchen")
        - Multiple: ha_get_state(["light.kitchen", "light.living_room", "sensor.temperature"])
        - Slim bulk: ha_get_state(["light.kitchen", "sensor.temperature"], fields=["state", "attributes"], attribute_keys=["brightness"])
        """
        # Parse projection params once up front so the bulk loop doesn't re-parse
        # the same string/CSV input per entity.
        try:
            parsed_fields = parse_string_list_param(fields, "fields", allow_csv=True)
        except ValueError as e:
            raise_tool_error(create_validation_error(str(e), parameter="fields"))
        try:
            parsed_attribute_keys = parse_string_list_param(
                attribute_keys, "attribute_keys", allow_csv=True
            )
        except ValueError as e:
            raise_tool_error(
                create_validation_error(str(e), parameter="attribute_keys")
            )

        # `attribute_keys` only takes effect when `attributes` is in the projected
        # field set (or `fields=None`). Surface a warning rather than silently
        # ignoring it.
        attribute_keys_no_effect = (
            parsed_attribute_keys is not None
            and parsed_fields is not None
            and "attributes" not in parsed_fields
        )

        if isinstance(entity_id, str):
            return await self._get_single_entity_state(
                entity_id,
                parsed_fields,
                parsed_attribute_keys,
                attribute_keys_no_effect,
            )
        return await self._get_bulk_entity_states(
            entity_id, parsed_fields, parsed_attribute_keys, attribute_keys_no_effect
        )


def register_search_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register search and discovery tools with the MCP server."""
    smart_tools = kwargs.get("smart_tools")
    if not smart_tools:
        raise ValueError("smart_tools is required for search tools registration")
    register_tool_methods(mcp, SearchTools(client, smart_tools))
