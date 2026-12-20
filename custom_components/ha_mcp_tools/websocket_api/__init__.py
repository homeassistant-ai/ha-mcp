"""In-process WebSocket command surface for the ha_mcp_tools component.

This module registers versioned ``ha_mcp_tools/*`` WebSocket commands that the
ha-mcp server calls in-process (same HA core, no REST/WS round-trips) behind a
capability gate. The info handshake advertises command capabilities and
feature flags. The handshake itself needs no capability.

* ``ha_mcp_tools/info`` — the handshake: ``schema_version`` + ``capabilities[]``
  + ``component_version`` + advisory ``limits`` + the instance ``timezone``
  (an additive field consumers detect by presence — no capability entry). One
  cached probe tells the server which commands are live (capability
  negotiation, NOT a version floor).
* ``ha_mcp_tools/search`` — a unified in-process search over live registries and
  states, joined and scored, mirroring today's ``ha_search`` response envelope.
  The search_entity_membership flag gates opt-in generic group metadata.
  The search_unified flag covers area/floor resolution, state filtering before
  pagination, queryless listing, and search windows beyond the advisory limit.
* ``ha_mcp_tools/hidden_entities`` — the entity_ids a visibility filter hides,
  resolved as the search does, for the reads the server filters itself.
* ``ha_mcp_tools/exposure_settings`` and ``ha_mcp_tools/sensor_option_check`` —
  Core's assistants and stored exposure settings, and the checks of Core's own
  settings tool on a sensor's options. See ``entity_settings.py``.
* ``ha_mcp_tools/overview`` — the raw in-process reads the server's
  ``get_system_overview`` + ``ha_get_overview`` wrapper consume (states,
  services, entity/device/area registries, ``hass.config``, persistent
  notifications, repairs issues) in one call, so the server builds its existing
  overview envelope with no extra HA round-trips.
* ``ha_mcp_tools/helpers_list`` — collection helpers (the stored items
  ``<type>/list`` returns) AND flow helpers (``ConfigEntry.options``/``title``/``entry_id`` —
  never ``entry.data``), each with the CURRENT entity_id + display name from the
  registry (renamed helpers show current values — issue #1794), closing the
  documented "flow helpers cannot be listed" gap with no OptionsFlow dance. The
  response's ``covered_types`` names which helper_type values were authoritatively
  enumerated, so the server falls back to its legacy ``<type>/list`` path for an
  uncovered type (``person`` and ``tag``, whose lists add more than the stored
  items) instead of trusting an
  empty result. A custom-only helper integration is listed with ``options: None``
  and ``options_withheld`` (see ``flow_domains._flow_helper_domains``).
* ``ha_mcp_tools/states`` — a bulk state read: ``State.as_dict()`` for each
  requested entity_id (a pure ``hass.states.get`` in-memory read) plus the list
  of ids with no state, so the server's ``ha_get_state`` serves a 100-entity
  bulk call from one in-process frame instead of up to 100 REST GETs. The body
  is the REST ``/api/states/<id>`` serialization with the live
  ``last_reported``, which Core's cached one can lag; the server maps
  found/missing onto its per-id error contract.
* ``ha_mcp_tools/blueprint_get`` — the full body of one installed blueprint
  (``{metadata, config, yaml}``), which core's ``blueprint/list`` never returns (it
  serves only ``{metadata}``). The path is jailed under the folder of Core's
  blueprint store for the domain (symlink-safe containment, mirroring the
  file-tool jail) and the file read + parse run off the event loop in the async
  prep. ``!input`` markers are preserved; every other custom tag (``!secret`` /
  ``!include`` / …) is neutralized to ``None`` at load time, so no resolved
  secret plaintext can ever reach the body.
* ``ha_mcp_tools/blueprint_validate``, ``ha_mcp_tools/blueprint_consumers``,
  ``ha_mcp_tools/blueprint_domains`` and ``ha_mcp_tools/blueprint_yaml`` — Core's
  compatibility check of a blueprint before ``blueprint/save``, which skips it,
  the entities built on a blueprint, which ``search/related`` cannot list for a
  template blueprint, the domains Core keeps blueprint stores for, and a
  blueprint as Core has loaded it (Core's dump: ``!include`` and ``!env_var``
  already resolved, unlike ``blueprint_get``). See ``blueprint_checks.py``.
* ``ha_mcp_tools/device_get`` — one device registry entry by id
  (``{device: <DeviceEntry.dict_repr> | None}``), so a single-device lookup no
  longer pulls the entire device registry. The body is core's
  ``DeviceEntry.dict_repr`` returned VERBATIM — byte-identical to one element of
  ``config/device_registry/list`` (which sends ``json_bytes(entry.dict_repr)``)
  by construction, since this command's ``connection.send_result`` runs the same
  JSON encoder over the same dict. Consumers keep their own transforms over the
  raw shape; ``device`` is ``None`` when no such device exists, else a sibling
  ``effective_area_id`` carries the area Core places it in. With
  ``include_entities`` set, a sibling ``entities`` key carries the device's
  entity-registry rows (``RegistryEntry.as_partial_dict``, the
  ``config/entity_registry/list`` shape, disabled entities included) so listing a
  device's entities no longer pulls the whole entity registry either — the raw
  DeviceEntry stays untouched; the join is a sibling.
* ``ha_mcp_tools/device_list`` — every device registry entry as that same raw
  ``DeviceEntry.dict_repr`` shape plus ``effective_area_id``
  (``{devices: [...]}``): the in-process
  equivalent of ``config/device_registry/list`` served through the component
  seam, so ``ha_get_device`` list mode need not mix a legacy WS read with the
  component path.
* ``ha_mcp_tools/entity_enrich`` — the names behind an entity's ids, its
  effective area and its ``has_entity_name``, for a set of entity_ids
  (``{entities: {id: {effective_area_id, area, floor, labels, full_name,
  has_entity_name, friendly_name}}}``). ``full_name`` is the
  composed name the overview serves as ``full_name`` (search's ``name`` falls
  back to friendly_name where it is None). Lets ``ha_get_entity`` add the
  resolved-name enrichment fields the raw registry entry lacks (it carries
  ``area_id`` / label *ids*, not resolved names) without the caller fanning out
  its own area/floor/label registry reads. Registry-only entities (no state) are
  enriched too; only ``friendly_name`` comes from the state.
* ``ha_mcp_tools/entity_aliases`` — Core's own names for a set of entity_ids
  (``er.async_get_entity_aliases``), which the statistics listing's query
  matches.
* ``ha_mcp_tools/dashboards`` — Lovelace dashboards read in-process, four modes.
  ``list`` returns each dashboard's ``LovelaceConfig.config`` as Core's
  ``lovelace/dashboards/list`` sends it, with an additive per-row ``mode`` so the
  server can exclude YAML dashboards, and ``update_fields``, the keys Core's
  dashboard update schema accepts (omitted when unreadable); ``get`` returns one dashboard's config body
  (``await store.async_load`` in the async prep) with a structured
  ``yaml_excluded`` status for YAML-mode dashboards (the server falls back to
  legacy for those — a YAML body may carry resolved ``!secret`` plaintext);
  ``search`` walks every STORAGE dashboard's views/cards/sections (plus view-level
  badges and sections-view header cards) for a query substring (capped at 200 with a
  ``truncated`` flag); ``docs`` returns every STORAGE dashboard's config in one
  frame for the server's card search. YAML-dashboard bodies are never emitted. All
  Store loads run in :func:`_dashboards_prep`.
* ``ha_mcp_tools/services_list`` — the REST ``/api/services`` service catalog
  (``async_get_all_descriptions``) joined with the ``services`` backend
  translations (``async_get_translations``), both loaded in the async prep, with
  Core's ``description_placeholders`` filled in. Filtered by ``domain`` (exact) only; the server re-runs its exact query filter +
  pagination over the payload. No ``query`` coarse-filter (a per-service superset of
  the server's concatenation-based filter cannot be built cheaply, and no consumer
  forwards ``query``).
* ``ha_mcp_tools/reference_data`` — the service index + entity-id universe the
  config-reference validator of servers released before ``config_references``
  consumes (kept for them): ``{services: [{domain, services:{name:{}}}],
  entity_ids: [...]}``. The ``services`` shape is the REST ``/api/services`` list
  (bodies are empty dicts — those validators index only the names);
  ``entity_ids`` is every ``hass.states.async_all()`` id. With
  ``include_targets`` (flag ``reference_data_targets``) it adds the device,
  area, floor and label registry ids, for their target checks. Pure, no prep.
* ``ha_mcp_tools/automation_config`` — Core's automation validator run on a
  proposed config (``validate``: Core's ``validation_status`` and humanized
  error), Core's trigger/condition descriptions (``describe``), and an
  automation's or, with ``domain: "script"`` (capability ``script_lookup``), a
  script's registry row, validation repair issue and references (``lookup``).
  See ``automation_config.py``.
* ``ha_mcp_tools/config_references`` — a proposed automation, script or scene
  validated by Core, its references collected by Core's own helpers and
  checked against Core's registries, and each entity target put to Core's
  target lookups (the editor's target pickers). See ``config_references.py``.
* ``ha_mcp_tools/flow_outline`` — the steps Core declares for a schema-based
  config or options flow (most helper flows): each form's fields as Core
  serializes a form it shows, and the step that follows it, read from the
  loaded flow handler on every call. A form or next step Core computes from
  earlier answers is marked, not evaluated. On Home Assistant 2026.12 each
  declared form's fields carry Core's labels and help text, from Core's flow
  formatter. See ``flow_outline.py``.
* ``ha_mcp_tools/flow_step`` — starts, inspects, answers or aborts a config,
  options, reconfigure, subentry or Repairs fix flow through Core's own flow
  tools of its Home Assistant LLM API, called in process as the connection's
  user, with full ids and the texts Core's formatter does not present (submit
  label, menu option descriptions, select option and object field labels).
  See ``flow_step.py``.
* ``ha_mcp_tools/integration_search`` — Core's own search of the integrations
  and helpers that can be set up (``config__search_integrations``), its
  arguments and answer passed through. See ``core_tool.py``.
* ``ha_mcp_tools/llm_tool_call`` — calls a tool of any LLM API registered in
  Core but ha-mcp's own, as the connection's user, and returns Core's
  ``ToolResult`` whole. ``read_only`` refuses a tool Core does not annotate as
  read-only. See ``core_tool.py``.
* ``ha_mcp_tools/update_entities`` — every update state, restored ones
  included, with its integration, the names of its ``UpdateEntityFeature``
  flags and, for a loaded hassio entity, the kind its Core class gives it,
  which no state or REST answer carries. See ``update_entities.py``.
* ``ha_mcp_tools/config_file_items`` — the scripts, scenes and automations
  whose definition draws on a given config file, from the configuration loaded
  the way Core loads it. See ``config_file_items.py``.
* ``ha_mcp_tools/loaded_config`` — the automation or script definition Core
  has loaded and the file and line its YAML loader read it from, for one
  defined outside the storage Core's config API edits. See
  ``loaded_config.py``.
* ``ha_mcp_tools/recorder_status`` — the recorder's purge settings and oldest
  state, and whether it records an entity, which Core's API does not serve;
  with ``wait``, held until the recorder has finished its work. See
  ``recorder_status.py``.
* ``ha_mcp_tools/scene_ignored_domains`` — the domains the scene editor leaves
  out of a picked device's entities, read from the installed frontend build,
  the only place the list exists. See ``scene_editor.py``.
* ``ha_mcp_tools/config_keys`` — the top-level keys an automation or script
  config takes, read from Core's schema for the domain and the blueprint
  instance fields. See ``config_keys.py``.
* ``ha_mcp_tools/energy_suggestions`` — the energy, gas and water meters
  Settings > Energy suggests adding, computed by the installed frontend's own
  function on Core's statistics, preferences and states and the connected
  user's dismissals, with its map of the field each slot fills. Read only. See
  ``energy_suggestions.py``.
* ``ha_mcp_tools/config_entry_health`` — each config entry's health as the
  integration health dialog rates it, computed by the installed frontend's own
  function on the entry, its registry rows and states and the Repairs, system
  log, flow and setup answers the caller passes. Read only. See
  ``config_entry_health.py``.
* ``ha_mcp_tools/logbook_events`` — Core's own logbook query run in-process:
  ``EventProcessor`` with the REST flags (``timestamp=False`` ISO ``when``,
  ``include_entity_name=True``) and the ``logbook/get_events`` filter set
  (``entity_ids`` / ``device_ids`` / ``context_id``), so names, context fields
  and row shape come from Core itself; ``action_calls`` reads Core's action-call
  view, and ``page`` one bounded recorder page. The recorder read AND the result
  encoding run in the recorder executor, so
  the handler sends finished bytes instead of encoding on the event loop; the
  server's ``ha_get_logs`` logbook source prefers this command and keeps
  ``/api/logbook`` + ``logbook/get_events`` as its fallbacks.
* ``ha_mcp_tools/trace_context`` — Core's live trace store scanned in process
  for a run whose own context or ``context.parent_id`` matches the requested
  context, preferring a real run over a not-triggered diagnostic and returning
  the trace's ``as_extended_dict()`` (the frontend's trace-view/Download shape).
  The server's ``ha_get_automation_traces`` prefers this command and keeps
  Core's public ``trace/contexts`` (a run's own context) as its
  component-absent fallback; a parent context there is a not-found that names
  this command.
* ``ha_mcp_tools/search`` (``search_visibility`` capability) — the search command
  additionally accepts a raw ``visibility`` config dict; when present it excludes
  the server's opt-in hidden entities before counts/pagination (the pure
  :func:`_visibility_hidden_set` mirrors the server's ``hidden_entity_ids``, with
  the Assist dimension delegated to core's ``async_should_expose``), so
  ``ha_search`` can route through the component even with an active filter. A
  second ``search_visibility_allowlist_authorization`` capability declares that
  this component understands the ``allowlist_authorization`` wire key, which the
  server sends only to a component advertising it and which selects the revised
  precedence (an allowlist match authorizes past category, HA-hidden, and Assist
  filters). Without the key the component keeps the legacy conjunctive
  precedence, so it stays correct against an older released server that still
  resolves the old way in its own outbound scan. A degraded dimension (unknown
  ``exclude_category`` / empty-registry allowlist / unavailable Assist) fails
  open, and :func:`_visibility_warnings` returns the resolver-parity
  ``visibility_warnings`` carried by the response so filtering is not silently
  incomplete.
* ``ha_mcp_tools/server_entry`` returns the ID of the server config entry.

* ``ha_mcp_tools/call_event`` — fire a custom event on Core's own bus in-process
  and return the event's ``context`` plus the exact-event and ``MATCH_ALL``
  listener counts, read in the same synchronous pass, so the server's
  ``ha_call_event`` needs no separate ``GET /api/events`` before a fire. The
  event type travels in the message body, so Core accepts the same names its
  WebSocket ``fire_event`` command does; the server keeps ``state_changed`` on
  its REST path because ``APIEventView`` rebuilds that payload's state dicts.
* ``ha_mcp_tools/call_service`` — the FIRST write capability. Fires exactly one
  ``hass.services.async_call`` in-process and returns the REAL pre→post state
  transition for the target ``entity_ids`` — event-confirmed via an
  ``EVENT_STATE_CHANGED`` listener registered BEFORE the dispatch (closing the
  fast-entity race). The server's optional ``expected_state`` hint governs only WHEN
  the confirming state is settled — the waiter confirms on reaching it (skipping a
  multi-phase service's intermediate states and attribute-only noise) and immediate-
  matches an idempotent no-op — but the RETURNED transition is always the real
  observed one, never the hint. All awaiting work (the dispatch, the immediate-match,
  the bounded confirmation wait) runs in :func:`_call_service`. A component-side
  domain block refuses ``domain == "ha_mcp_tools"`` (case/whitespace-normalized)
  BEFORE any ``has_service``/dispatch, independent of (and in addition to) the
  server-side guard — so this second write path can NEVER be turned into an
  in-process invoker of the admin-gated ``ha_mcp_tools.*`` services
  (``get_caller_token`` → arbitrary config-dir file/YAML writes). A confirmation
  timeout is reported as ``partial`` (``success`` still holds); a failure BEFORE
  the dispatch raises, a failure AFTER it does not (the call already landed).
  A call asking for a response also returns ``changed_states``, every state
  written under the call's context (Core's REST call lists the same) followed
  by each target's state that is none of them, and a response Core rejects after the service ran comes back as ``response_error``.
  A ``HomeAssistantError`` such a call raises comes back as ``service_error``
  (``translation_key``, ``message``): it may have run.
* ``ha_mcp_tools/bulk_call_service`` — the BATCH write capability (D5a). One frame
  runs the D1 ``ha_mcp_tools`` domain block for EVERY operation FIRST, before any
  dispatch or listener: a batch is fail-closed — one refused op raises the whole
  frame and NOTHING dispatches, so no partial batch can smuggle a
  ``ha_mcp_tools.*`` (or unknown-service) op past the guard. It then registers ALL
  confirmation listeners in one synchronous pass BEFORE any dispatch
  (register-before-fire is trivially correct for the batch), fires the operations
  (``parallel`` by default, or sequentially), and waits on ONE shared deadline for
  every op's transition. A per-op ``async_call`` failure under ``parallel`` is
  captured on that op's result (``error`` + ``dispatched: false``) WITHOUT aborting
  the others; a post-dispatch confirmation timeout is ``partial``, never a failure.
  The batch handler reuses the single
  ``call_service`` guard / transition / diff helpers.
* ``ha_mcp_tools/template_diagnose`` — renders a template in-process and reports
  the stage (``compile`` / ``render`` / ``timeout`` / ``none``) and, for a
  failure, the error with the template ``line`` and ``source_line`` it points
  at, which Core's ``render_template`` drops (#2522). The render is guarded by
  Core's own ``async_render_will_timeout`` before the template is rendered on
  the loop; see
  :mod:`.template_diagnose`.

* ``ha_mcp_tools/config_entries`` — config entries as Core's
  ``config_entries/get`` rows (``ConfigEntry.as_json_fragment``) plus
  ``unique_id``, ``options`` and ``subentries``, filtered by ``domain`` and
  ``type_filter`` (Core's own integration-type match) or fetched by ``entry_id``.
  A row whose config flow Core has not loaded carries
  ``config_flow_loaded: false``: its ``supports_options``,
  ``supports_reconfigure`` and ``supported_subentry_types`` are no answer then.
  ``entry.data`` (integration credentials) is NEVER read; ``options`` is
  passed through a resolved-``!secret`` scrub (an options leaf equal to a
  ``secrets.yaml`` value becomes ``"**redacted**"``, loaded off the loop by
  :func:`_config_entries_prep`) — data minimization parity with the
  flow-helper indexing.
* ``ha_mcp_tools/registry_lookup`` — entity-registry rows
  (``RegistryEntry.as_partial_dict``, the ``config/entity_registry/list`` shape,
  disabled entities included) for a set of ``entity_ids`` or of ``unique_ids``
  under Core's ``(domain, platform)`` key (each with the ids that have no entry
  in a sibling ``missing`` list), or ALL entities bound to a ``config_entry_id``
  or to any of ``config_entry_ids``. The config-entry scan returns EVERY match —
  it does not reuse the single-valued ``_entities_by_config_entry`` index, so a
  multi-entity flow helper (utility_meter + its tariffs) does not silently lose
  its sub-entities. Exactly one target is required; a request with none raises
  ``HomeAssistantError`` rather than silently returning an empty result.
* ``ha_mcp_tools/system_snapshot`` — one consistent synchronous pass over the
  live objects the health path reads: ``config_entries`` (identity fields only —
  no options/subentries), ``issues`` (the ``_overview_repairs`` slice),
  ``entities`` (the ``registry_lookup`` row shape), ``states``
  (``State.as_dict()`` with the live ``last_reported``). ``include_*`` flags gate each section. Reading them in a
  single frame kills the 3x ``config_entries/get`` TOCTOU the server had.
* ``ha_mcp_tools/entity_lookup`` — registry entries whose ``unique_id`` matches
  (optionally narrowed by ``domain`` / ``platform``, or by ``config_scene``
  to the ``homeassistant`` platform's scenes, flag
  ``entity_lookup_config_scene``), returned as
  ``{matches: [{entity_id, unique_id, platform, domain, config_entry_id,
  categories, disabled_by, hidden_by, loaded}]}``, ``loaded`` whether the
  domain's entity component holds the entity (flag ``entity_lookup_loaded``).
  Multiple matches across platforms are all returned; the server picks. The in-process read is authoritative
  immediately (no registry-write settle retry).
* ``ha_mcp_tools/entity_users`` — the automations and scripts Core finds
  referencing an entity (``automations_with_entity`` / ``scripts_with_entity``),
  keyed as Core's ``search/related`` keys them.
* ``ha_mcp_tools/registries`` — the area / floor / label / category registries as
  the rows Core's ``config/<x>_registry/list`` sends (Core's own serializers,
  so a field Core adds is listed without a change here). Only the requested
  ``registries`` keys are present; ``category`` REQUIRES a non-empty ``category_scopes`` (categories are
  scoped) — a ``category`` request without one raises ``HomeAssistantError``
  rather than silently serving ``{}``. ``category_registry`` is imported
  function-locally (not needed at module top).
* ``ha_mcp_tools/registry_fields`` — the fields Core's commands take for a
  registry, and how Core keeps the fields of one of its entries (see
  ``registries._do_registry_fields``).

``ha_mcp_tools/config_get`` was withdrawn before release: it served an entity's
``raw_config``, whose freshness lags the config file between a write and the next
completed reload (no version marker distinguishes a fresh body from a stale one),
so a get racing a reload returned a pre-edit body. ``ha_config_get_{automation,
script}`` stay on the legacy REST path (which reads the fresh config file);
scenes were already legacy-only. YAML source support is planned for the dedicated
get tools (issue #2632).

Design notes that are load-bearing:

* **Capability negotiation, not version-lockstep.** ``CAPABILITIES`` combines
  command gates and feature flags. The server asks "do you support ``search``?" rather than "are you >= X". The
  manifest version is reported for display only.
* **Data minimization.** Flow-helper indexing reads ``ConfigEntry.options`` /
  ``title`` only — **never** ``ConfigEntry.data`` (integration credentials).
* **Search result bodies come from saved editor definitions.** Search matches
  automations, scripts and scenes against their loaded configuration. When
  requested, automation and script bodies come from the editor file with YAML
  tags preserved. A package match directs callers to ``ha_config_get_yaml``
  for the source. Scenes return metadata only.
* **Resolved secrets are scrubbed from the match corpus.** Because YAML bodies
  (and flow-helper options) can hold ``!secret`` values resolved to plaintext,
  a body leaf that exactly equals a ``secrets.yaml`` value is dropped before
  scoring (:func:`_load_secret_values`) — otherwise a query equal to a suspected
  secret would confirm it via ``match_in_config`` (a probe oracle). Blocked, not
  merely unemitted.
* **Event-loop hygiene.** Every registry/state join is a pure in-memory read
  over live data — run synchronously, no persistent index (always fresh, zero
  cache-invalidation surface). The blocking ``secrets.yaml`` read, for the
  match-corpus scrub and the scrub of emitted options, runs in the executor via
  the handlers' async helpers (:func:`_search_prep`,
  :func:`_helpers_list_prep`, :func:`_config_entries_prep`), never on the event
  loop; the first two also ask Core's loader for the helper flows when flow
  helpers are in scope.

Feature modules live here or in the parent package. Each exports COMMANDS,
FLAGS, or both. This registry owns the info handshake and combines the
declarations in FEATURE_MODULES.
The shared wrapper adds the command type, admin gate and caller context.
Return seam.PreSerializedResult for a payload already encoded off the loop.

Each module in FEATURE_MODULES declares ComponentCommand instances in COMMANDS
as described in docs/agents/custom-component.md#two-entries-one-command-surface.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from types import ModuleType
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from .. import (
    app_details,
    app_ingress,
    automation_config,
    blueprint_checks,
    config_entry_health,
    config_file_items,
    config_keys,
    config_references,
    core_contract,
    core_log_records,
    core_log_window,
    core_tool,
    dashboard_cards_ws,
    energy_suggestions,
    entity_restore,
    entity_settings,
    fault_log,
    file_ops,
    flow_outline,
    flow_step,
    helper_collections,
    history_page,
    loaded_config,
    log_time_window,
    recorder_status,
    registry_name_search,
    scene_editor,
    supervisor_log,
    system_log_entries,
    todo_items,
    update_entities,
)
from ..component_command import ComponentCommand
from ..const import COMPONENT_VERSION
from . import (
    bulk,
    call_event,
    call_service,
    config_entries,
    dashboards,
    logbook,
    lookups,
    oauth_callbacks,
    overview,
    registries,
    search,
    services,
    system,
    trace_context,
)
from .constants import LIMITS, SCHEMA_VERSION, WS_API_PREFIX
from .seam import PreSerializedResult

_LOGGER = logging.getLogger(__name__)


FEATURE_MODULES: tuple[ModuleType, ...] = (
    app_details,
    app_ingress,
    automation_config,
    blueprint_checks,
    bulk,
    call_event,
    call_service,
    config_entries,
    config_entry_health,
    config_file_items,
    config_keys,
    config_references,
    core_contract,
    core_log_records,
    core_log_window,
    core_tool,
    dashboard_cards_ws,
    dashboards,
    energy_suggestions,
    entity_restore,
    entity_settings,
    fault_log,
    file_ops,
    flow_outline,
    flow_step,
    helper_collections,
    history_page,
    loaded_config,
    log_time_window,
    logbook,
    lookups,
    oauth_callbacks,
    overview,
    recorder_status,
    registries,
    registry_name_search,
    scene_editor,
    search,
    services,
    supervisor_log,
    system,
    system_log_entries,
    todo_items,
    trace_context,
    update_entities,
)


async def _info(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Report the commands and flags available on either entry."""
    return {
        "schema_version": SCHEMA_VERSION,
        "component_version": COMPONENT_VERSION,
        "capabilities": list(CAPABILITIES),
        "limits": dict(LIMITS),
        "timezone": _config_time_zone(hass),
    }


def _config_time_zone(hass: HomeAssistant) -> str:
    return hass.config.time_zone


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(name="info", schema={}, handler=_info, capability=None),
    *(
        command
        for module in FEATURE_MODULES
        for command in getattr(module, "COMMANDS", ())
    ),
)
FLAGS: tuple[str, ...] = tuple(
    flag for module in FEATURE_MODULES for flag in getattr(module, "FLAGS", ())
)
CAPABILITIES = sorted(
    {command.capability for command in COMMANDS if command.capability is not None}
    | set(FLAGS)
)


def async_register_commands(hass: HomeAssistant) -> None:
    """Register the ``ha_mcp_tools/*`` WebSocket commands.

    Called from BOTH config-entry setups since component 2.1.0: the tools entry
    (alongside its service registrations) and the server entry (#2289/#2291).
    The surface is entry-agnostic — every handler reads HA-core state, none of
    it the tools entry's ``hass.data`` — so a server-entry-only install gets it
    too; only the filesystem/YAML HA *services* remain tools-entry-only.

    Idempotent: HA's ``async_register_command`` overwrites an existing handler,
    so re-running on a config-entry reload, or from both entries on a dual-entry
    install, is harmless.

    There is NO unregister. HA's ``websocket_api`` exposes no counterpart to
    ``async_register_command``, so the commands outlive an entry unload and stay
    on the connection surface until Home Assistant restarts. That is deliberate
    and accepted (#2292). Unloading one entry must not strip the surface the
    other entry still serves from, and a surface left behind by a FULLY unloaded
    component holds no privilege of its own: every handler works off live
    HA-core state rather than anything the unloaded entry cached, HA core
    authenticates the connection, and ``@require_admin`` gates each command — so
    a caller reaching it can already do the same through HA's own WS API. The
    service-dispatching writes enforce D1: they refuse
    ``domain == "ha_mcp_tools"`` unconditionally. Dashboard edits do not dispatch
    services: they use Core's Lovelace storage API under the same admin gate as
    ``lovelace/config/save``. Server-entry updates retain their own live-entry
    and option validation. These commands do not grant access to the privileged
    filesystem/YAML services, which
    :func:`~custom_components.ha_mcp_tools._async_unload_tools_entry` does remove
    on unload. Admin-gated commands answering from live core state until the
    next restart is the trade this makes.
    """
    for command in COMMANDS:
        schema = {
            vol.Required("type"): f"{WS_API_PREFIX}/{command.name}",
            **command.schema,
        }
        websocket_api.async_register_command(
            hass, _build_handler(schema, command.handler)
        )
    loaded_config.async_follow_loads(hass)
    _LOGGER.debug(
        "Registered ha_mcp_tools WS commands: schema_version=%s capabilities=%s",
        SCHEMA_VERSION,
        CAPABILITIES,
    )


def _build_handler(
    schema: dict[Any, Any],
    handler: Callable[[HomeAssistant, dict[str, Any]], Awaitable[Any]],
) -> Any:
    """Apply the same authorization and transport to every command."""

    @websocket_api.websocket_command(schema)
    @websocket_api.require_admin
    @websocket_api.async_response
    async def _handler(
        hass: HomeAssistant, connection: Any, msg: dict[str, Any]
    ) -> None:
        msg["ha_mcp_context"] = connection.context(msg)
        result = await handler(hass, msg)
        if isinstance(result, PreSerializedResult):
            # Already encoded off the event loop (large payloads): sending the
            # bytes skips the synchronous encode ``send_result`` would run on
            # the loop. See ``seam.PreSerializedResult``.
            connection.send_message(result.payload)
        else:
            connection.send_result(msg["id"], result)

    return _handler
