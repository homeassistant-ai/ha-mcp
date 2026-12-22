"""Wire contract constants and limits for the WebSocket commands."""

from __future__ import annotations

import re

from homeassistant.generated.config_flows import FLOWS

from ..oauth_redirect_allowlist import MAX_OAUTH_CALLBACK_LENGTH, MAX_OAUTH_CALLBACKS

__all__ = [
    "ALL_SEARCH_TYPES",
    "CALL_SERVICE_DEFAULT_TIMEOUT",
    "CALL_SERVICE_MAX_TIMEOUT",
    "CONFIG_SEARCH_TYPES",
    "DEFAULT_LIMIT",
    "ENTITY_COMPONENTS_KEY",
    "FLOW_HELPER_DOMAINS",
    "FUZZY_THRESHOLD",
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
    "WS_API_PREFIX",
    "_SPLIT_RE",
]

# --- Wire contract -----------------------------------------------------------
WS_API_PREFIX = "ha_mcp_tools"

# Wire-format generation of the request/response envelopes. Bumped only on an
# *incompatible* shape change to an existing command; additive fields do not
# bump it (the server checks ``schema_version >= N`` before using a new shape).
SCHEMA_VERSION = 1

# The registry kinds ``ha_mcp_tools/registries`` can serve. The WS schema gates
# on this so an out-of-range kind never reaches the reader; ``category`` also
# requires ``category_scopes`` (categories are scoped).
REGISTRY_KINDS = ("area", "floor", "label", "category")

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

# Core's generated FLOWS["helper"]: the default without the async pre-step, the
# fallback when its loader read fails, and the split that decides whose options are
# withheld (``custom_domains = flows - FLOW_HELPER_DOMAINS``). Indexed from
# options/title, NEVER entry.data.
FLOW_HELPER_DOMAINS = frozenset(FLOWS["helper"])

# Every ``EntityComponent`` self-registers here (core's
# ``entity_component.DATA_INSTANCES``), so this is how each entity's ``_config``
# is reached for a helper outside the storage. See :func:`_entity_configs`.
ENTITY_COMPONENTS_KEY = "entity_components"

_SPLIT_RE = re.compile(r"[._\-\s]+")
