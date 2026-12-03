"""Wire contract constants, capabilities and limits for the WebSocket commands."""

from __future__ import annotations

import re

from homeassistant.generated.config_flows import FLOWS

from .. import (
    automation_config,
    card_definitions,
    config_entry_health,
    config_file_items,
    config_keys,
    config_references,
    core_contract,
    energy_suggestions,
    entity_restore,
    flow_format,
    flow_outline,
    flow_record,
    helper_collections,
    history_page,
    loaded_config,
    recorder_status,
    scene_editor,
    todo_items,
    update_entities,
)
from ..oauth_redirect_allowlist import MAX_OAUTH_CALLBACK_LENGTH, MAX_OAUTH_CALLBACKS
from . import logbook as _logbook
from . import trace_context as _trace_context

__all__ = [
    "ALL_SEARCH_TYPES",
    "BLUEPRINT_DOMAINS",
    "CALL_SERVICE_DEFAULT_TIMEOUT",
    "CALL_SERVICE_MAX_TIMEOUT",
    "CAPABILITIES",
    "COLLECTION_HELPER_DOMAINS",
    "CONFIG_SEARCH_TYPES",
    "DEFAULT_LIMIT",
    "ENTITY_COMPONENTS_KEY",
    "FLOW_HELPER_DOMAINS",
    "FUZZY_THRESHOLD",
    "HELPERS_LIST_COLLECTION_DOMAINS",
    "HIDDEN_SCORE_PENALTY",
    "LIMITS",
    "MAX_OAUTH_CALLBACK_LENGTH",
    "MAX_OAUTH_CALLBACKS",
    "MAX_BODY_BYTES",
    "MAX_RESULTS",
    "REGISTRY_KINDS",
    "SCHEMA_VERSION",
    "SEARCH_TYPE_AUTOMATION",
    "SEARCH_TYPE_ENTITY",
    "SEARCH_TYPE_HELPER",
    "SEARCH_TYPE_SCENE",
    "SEARCH_TYPE_SCRIPT",
    "SERVER_ENTRY_UPDATE_FLUSH_DELAY_S",
    "SERVER_ENTRY_UPDATE_MAX_PIP_SPEC",
    "WS_API_PREFIX",
    "WS_BLUEPRINT_GET",
    "WS_BULK_CALL_SERVICE",
    "WS_CALL_EVENT",
    "WS_CALL_SERVICE",
    "WS_CONFIG_ENTRIES",
    "WS_DASHBOARDS",
    "WS_DASHBOARD_EDIT",
    "WS_DEVICE_GET",
    "WS_DEVICE_LIST",
    "WS_ENTITY_ALIASES",
    "WS_ENTITY_ENRICH",
    "WS_ENTITY_LOOKUP",
    "WS_EXPOSURE",
    "WS_HELPERS_LIST",
    "WS_INFO",
    "WS_LOGBOOK_EVENTS",
    "WS_OAUTH_CALLBACKS",
    "WS_OAUTH_CALLBACKS_UPDATE",
    "WS_OVERVIEW",
    "WS_REFERENCE_DATA",
    "WS_REGISTRIES",
    "WS_REGISTRY_FIELDS",
    "WS_REGISTRY_LOOKUP",
    "WS_SEARCH",
    "WS_SERVER_ENTRY",
    "WS_SERVER_ENTRY_UPDATE",
    "WS_SERVICES_LIST",
    "WS_STATES",
    "WS_SYSTEM_SNAPSHOT",
    "WS_TEMPLATE_DIAGNOSE",
    "WS_TRACE_CONTEXT",
    "_SPLIT_RE",
]

# --- Wire contract -----------------------------------------------------------
WS_API_PREFIX = "ha_mcp_tools"
WS_INFO = f"{WS_API_PREFIX}/info"
WS_SEARCH = f"{WS_API_PREFIX}/search"
WS_OVERVIEW = f"{WS_API_PREFIX}/overview"
WS_HELPERS_LIST = f"{WS_API_PREFIX}/helpers_list"
WS_STATES = f"{WS_API_PREFIX}/states"
WS_BLUEPRINT_GET = f"{WS_API_PREFIX}/blueprint_get"
WS_DEVICE_GET = f"{WS_API_PREFIX}/device_get"
WS_DEVICE_LIST = f"{WS_API_PREFIX}/device_list"
WS_ENTITY_ENRICH = f"{WS_API_PREFIX}/entity_enrich"
WS_ENTITY_ALIASES = f"{WS_API_PREFIX}/entity_aliases"
WS_EXPOSURE = f"{WS_API_PREFIX}/exposure"
WS_CONFIG_ENTRIES = f"{WS_API_PREFIX}/config_entries"
WS_REGISTRY_LOOKUP = f"{WS_API_PREFIX}/registry_lookup"
WS_SYSTEM_SNAPSHOT = f"{WS_API_PREFIX}/system_snapshot"
WS_ENTITY_LOOKUP = f"{WS_API_PREFIX}/entity_lookup"
WS_REGISTRIES = f"{WS_API_PREFIX}/registries"
WS_REGISTRY_FIELDS = f"{WS_API_PREFIX}/registry_fields"
WS_DASHBOARDS = f"{WS_API_PREFIX}/dashboards"
WS_DASHBOARD_EDIT = f"{WS_API_PREFIX}/dashboard_edit"
WS_SERVICES_LIST = f"{WS_API_PREFIX}/services_list"
WS_REFERENCE_DATA = f"{WS_API_PREFIX}/reference_data"
WS_LOGBOOK_EVENTS = f"{WS_API_PREFIX}/logbook_events"
WS_TRACE_CONTEXT = f"{WS_API_PREFIX}/trace_context"
WS_SERVER_ENTRY = f"{WS_API_PREFIX}/server_entry"
WS_SERVER_ENTRY_UPDATE = f"{WS_API_PREFIX}/server_entry_update"
WS_CALL_EVENT = f"{WS_API_PREFIX}/call_event"
WS_CALL_SERVICE = f"{WS_API_PREFIX}/call_service"
WS_BULK_CALL_SERVICE = f"{WS_API_PREFIX}/bulk_call_service"
WS_TEMPLATE_DIAGNOSE = f"{WS_API_PREFIX}/template_diagnose"
WS_OAUTH_CALLBACKS = f"{WS_API_PREFIX}/oauth_callbacks"
WS_OAUTH_CALLBACKS_UPDATE = f"{WS_API_PREFIX}/oauth_callbacks_update"

# Wire-format generation of the request/response envelopes. Bumped only on an
# *incompatible* shape change to an existing command; additive fields do not
# bump it (the server checks ``schema_version >= N`` before using a new shape).
SCHEMA_VERSION = 1

# Advertised command support and additive feature flags; the server gates
# each consumer on ``capability in caps.capabilities``. Never remove an entry
# without a major bump. (``info`` is always present in 1.1.0+, so it carries no
# capability key of its own.)
CAPABILITIES: list[str] = [
    "search",
    # Location/state filters precede pagination; search accepts any result window.
    "search_unified",
    "search_editor_bodies",
    "search_entry_references",
    "search_disabled_entities",
    "registry_name_search",
    # A flag on search: gates its additive result_fields request and generic
    # is_group/member_entity_ids response fields.
    "search_entity_membership",
    # A flag on search and overview: an entity row carries the name Core
    # composes (``name`` on a search record, ``full_name`` on an overview
    # registry row) and search matches on it.
    "entity_composed_name",
    "overview",
    "helpers_list",
    "states",
    "blueprint_get",
    # A flag on blueprint_get: gates its additive ``yaml`` result field (the raw
    # on-disk blueprint text). The server only asks for the text when this is
    # advertised, so an older build simply serves the parsed body and the server
    # looks for the text elsewhere.
    "blueprint_text",
    # A flag on the read_file service: gates its ``keep_line_endings`` field,
    # which returns CRLF as stored. The server's file auto-backup asks for it
    # only when this is advertised; an older build rejects the unknown field.
    "read_file_line_endings",
    "device_get",
    "device_list",
    # A semantic flag shared by every device-registry-backed read. Components
    # predating this flag enumerate only Core's main ``devices`` collection and
    # cannot provide authoritative Core 2026.9 child-device/effective-area data.
    # A newer server therefore falls back to Core's native registry endpoints
    # unless this flag accompanies the individual command capability.
    "device_registry_child_semantics",
    "entity_enrich",
    "entity_aliases",
    # A flag on entity_enrich: each entity carries ``full_name``, the name Core
    # composes, as the overview's ``full_name``.
    "entity_enrich_full_name",
    "exposure",
    # A flag on exposure: each ``entity_info`` row carries ``full_name``, the
    # name Core composes, as entity_enrich does.
    "exposure_full_name",
    "config_entries",
    # A flag on config_entries: gates its opt-in ``include_subentry_data``, the
    # scrubbed subentry ``data`` the server's config_subentry backups capture.
    "config_entries_subentry_data",
    # A flag on config_entries: gates its ``type_filter``, Core's own match for
    # the REST list's ``?type=``, so the server lists by type in one read.
    "config_entries_type_filter",
    "registry_lookup",
    "system_snapshot",
    "entity_lookup",
    # A flag on entity_lookup: each match carries ``loaded``, whether the
    # domain's entity component holds the entity.
    "entity_lookup_loaded",
    "registries",
    "registry_fields",
    "dashboards",
    "dashboard_edit",
    # A flag, not a standalone command: gates the additive whole-document
    # search-result keys on ``ha_mcp_tools/dashboards`` mode=search
    # (``document_matches`` + ``yaml_skipped`` + ``load_failed``, issue #2008).
    # The server's ha_search dashboard bucket routes through the component only
    # when this is advertised — an older component without the keys would
    # silently narrow coverage to the card-scoped walk and hide load failures.
    "dashboards_doc_search",
    # A flag on ``ha_mcp_tools/dashboards``: gates mode=docs, every storage
    # dashboard's config in one frame for the server's card search (#2694).
    "dashboards_docs",
    "services_list",
    "reference_data",
    # A flag on reference_data: gates its opt-in ``include_targets`` (device,
    # area, floor and label registry ids for the reference validator of
    # servers released before ``config_references``).
    "reference_data_targets",
    # Core's own logbook processor run in-process (REST flags: ISO ``when``,
    # entity names) with the entity/device/context filter set; the server's
    # ``ha_get_logs`` logbook source prefers it and falls back to REST/WS.
    *_logbook.CAPABILITIES,
    *_trace_context.CAPABILITIES,
    # A flag, not a standalone command: gates the optional ``visibility`` param
    # the server may pass to ``ha_mcp_tools/search`` so an old component that
    # would ignore the param is never sent it (param-sniffing is banned for
    # routing; the CAPABILITIES flag is what the server gates on).
    "search_visibility",
    # A semantic flag on search_visibility: this component understands the
    # ``allowlist_authorization`` wire key (revised allowlist precedence). The
    # server sends that key only to a component advertising this flag, and with
    # an active allowlist requires the flag or falls back to its legacy resolver.
    "search_visibility_allowlist_authorization",
    # A semantic flag on search_visibility: this component understands the
    # ``enforce`` wire key and then omits the config records that reference a
    # hidden entity. The server sends an enforcing search here only with it.
    "search_visibility_enforce",
    "server_entry",
    # A flag on server_entry: gates its ``install_pending`` field, whether the
    # configured spec still waits for its install.
    "server_entry_install_pending",
    # The WRITE counterpart of ``server_entry`` (Phase 3). The server gates its
    # ``ha_dev_manage_server(update_source)`` embedded-mode direct-write on this; an
    # old component that lacks it is never sent the frame and the server stays on its
    # legacy options-flow submit.
    "server_entry_update",
    # The event WRITE capability. The server gates its ``ha_call_event``
    # component route on this; without it the tool uses Core's WebSocket
    # ``fire_event`` command.
    "call_event",
    # The first service WRITE capability (Phase 3). The server gates its
    # ``ha_call_service`` component route on this; an old component that lacks
    # it is never sent a component write and stays on the legacy REST path.
    "call_service",
    # The BATCH write capability (Phase 3, D5a). The server gates its bulk-control
    # component route on this; a component that lacks it is never sent a batch
    # write and stays on the legacy per-entity path.
    "bulk_call_service",
    # The server's ha_eval_template asks for a failed template's line only when
    # this is advertised; without it the error is returned as Core reported it.
    "template_diagnose",
    # Read and replace the none-mode OAuth callback allowlist (#2427); the
    # settings panel offers the editor only when this is advertised.
    "oauth_callbacks",
    *helper_collections.CAPABILITIES,
    *entity_restore.CAPABILITIES,
    core_contract.CAPABILITY,
    core_contract.INTEGRATION_CAPABILITY,
    todo_items.CAPABILITY,
    update_entities.CAPABILITY,
    flow_record.CAPABILITY,
    flow_record.REPAIRS_CAPABILITY,
    flow_outline.CAPABILITY,
    flow_format.CAPABILITY,
    scene_editor.CAPABILITY,
    config_keys.CAPABILITY,
    energy_suggestions.CAPABILITY,
    config_entry_health.CAPABILITY,
    automation_config.CAPABILITY,
    automation_config.SCRIPT_LOOKUP_CAPABILITY,
    config_references.CAPABILITY,
    config_file_items.CAPABILITY,
    loaded_config.CAPABILITY,
    recorder_status.CAPABILITY,
    *card_definitions.CAPABILITIES,
    history_page.CAPABILITY,
    "fault_log",
    "system_log_entries",
    "core_log_window",
    "core_log_records",
    "supervisor_log",
    "log_time_window",
    "app_ingress",
]

# The registry kinds ``ha_mcp_tools/registries`` can serve. The WS schema gates
# on this so an out-of-range kind never reaches the reader; ``category`` also
# requires ``category_scopes`` (categories are scoped).
REGISTRY_KINDS = ("area", "floor", "label", "category")

# Blueprint domains this component will read a body for. Mirrors core's blueprint
# domains; the WS schema gates on it so an out-of-range domain never reaches the
# path jail. Kept next to the blueprint command it governs.
BLUEPRINT_DOMAINS = ("automation", "script")

# Advisory caps advertised in ``info.limits`` so no single WS frame balloons.
MAX_RESULTS = 500
MAX_BODY_BYTES = 1_000_000
LIMITS = {"max_results": MAX_RESULTS, "max_body_bytes": MAX_BODY_BYTES}

DEFAULT_LIMIT = 10


# ``call_service`` confirmation-wait bounds. The default mirrors the legacy
# ``ha_call_service`` 10s subscribe-and-sample window; the cap bounds a
# caller-supplied ``timeout`` (schema ``vol.Range``) so a single write frame can
# never park the WS connection for longer than this. ``blocking=True`` only means
# HA finished DISPATCHING — a mesh device (Zigbee/Z-Wave) may still be settling —
# so the wait is bounded and its expiry is ``partial``, never a failure (D4).
CALL_SERVICE_DEFAULT_TIMEOUT = 10.0
CALL_SERVICE_MAX_TIMEOUT = 60.0

# Delay before ``server_entry_update``'s deferred ``async_update_entry`` fires, so
# the WS ``{scheduled: True}`` response flushes to the calling (embedded) server
# BEFORE the resulting entry reload tears that server's thread down. Mirrors the
# server side's ``tools_dev.SELF_ACTION_FLUSH_DELAY_S`` (its legacy options-flow
# self-restart uses the same headroom for the ingress/webhook hop).
SERVER_ENTRY_UPDATE_FLUSH_DELAY_S = 1.0

# pip_spec defence-in-depth cap (the SERVER already validates per D6): a single-line
# requirement string under this many chars. Mirrors ``tools_dev._update_source``.
SERVER_ENTRY_UPDATE_MAX_PIP_SPEC = 500

# Fuzzy floor + hidden penalty, mirrored from the server so the two scorers do
# not drift (guarded by the golden parity test).
FUZZY_THRESHOLD = 70
HIDDEN_SCORE_PENALTY = 20

# --- Search surfaces ---------------------------------------------------------
SEARCH_TYPE_ENTITY = "entity"
SEARCH_TYPE_AUTOMATION = "automation"
SEARCH_TYPE_SCRIPT = "script"
SEARCH_TYPE_SCENE = "scene"
SEARCH_TYPE_HELPER = "helper"
SEARCH_TYPE_CONFIG_ENTRY = "config_entry"
ALL_SEARCH_TYPES = [
    SEARCH_TYPE_ENTITY,
    SEARCH_TYPE_AUTOMATION,
    SEARCH_TYPE_SCRIPT,
    SEARCH_TYPE_SCENE,
    SEARCH_TYPE_HELPER,
    SEARCH_TYPE_CONFIG_ENTRY,
]
# raw_config surfaces reached via each domain's EntityComponent in hass.data.
CONFIG_SEARCH_TYPES = (
    SEARCH_TYPE_AUTOMATION,
    SEARCH_TYPE_SCRIPT,
    SEARCH_TYPE_SCENE,
)

# Collection ("storage collection") helpers — entities in the state machine.
# Matched on entity_id / friendly_name AND the live state-attribute body (an
# input_select's ``options``, an input_number's ``min``/``max``/``step``, …).
COLLECTION_HELPER_DOMAINS = frozenset(helper_collections.FRONTEND_HELPER_DOMAINS)
# Core's generated FLOWS["helper"]: the default without the async pre-step, the
# fallback when its loader read fails, and the split that decides whose options are
# withheld (``custom_domains = flows - FLOW_HELPER_DOMAINS``). Indexed from
# options/title, NEVER entry.data.
FLOW_HELPER_DOMAINS = frozenset(FLOWS["helper"])

# Collection helper domains enumerated by ``ha_mcp_tools/helpers_list``: the
# collection helpers ``search`` indexes PLUS zone, which ``ha_get_zone`` and the
# server's ``ha_config_list_helpers`` read through it. Kept SEPARATE from
# :data:`COLLECTION_HELPER_DOMAINS` so zones are not indexed as "helpers" by
# ``ha_mcp_tools/search``.
#
# Each is read from its storage collection, which is exactly what its stock
# ``<type>/list`` handler sends. ``person/list`` also sends the YAML persons
# and ``tag/list`` adds registry names, so those two are left OUT of
# ``covered_types`` and the server lists them with ``person/list`` /
# ``tag/list``. See :func:`do_helpers_list`.
HELPERS_LIST_COLLECTION_DOMAINS = COLLECTION_HELPER_DOMAINS | frozenset({"zone"})

# Every ``EntityComponent`` self-registers here (core's
# ``entity_component.DATA_INSTANCES``), so this is how each entity's ``_config``
# is reached for a helper outside the storage. See :func:`_entity_configs`.
ENTITY_COMPONENTS_KEY = "entity_components"

_SPLIT_RE = re.compile(r"[._\-\s]+")
