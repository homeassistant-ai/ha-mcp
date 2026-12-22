"""The ``config_entries`` read command."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import HANDLERS, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_bytes

from ..component_command import ComponentCommand
from .registry import _mapping_values, _plainify
from .secrets import _load_secret_scrub, _scrub_secret_values


# =============================================================================
# ha_mcp_tools/config_entries
# =============================================================================
def _do_config_entries(
    hass: HomeAssistant,
    params: dict[str, Any],
    *,
    secret_values: frozenset[str] = frozenset(),
    secret_scrub_degraded: bool = False,
    type_matched_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Return config entries as Core's ``config_entries/get`` rows, extended.

    Each row is Core's ``ConfigEntry.as_json_fragment`` plus ``unique_id``,
    ``options`` and ``subentries``, and ``config_flow_loaded: false`` on a row
    whose config flow Core has not loaded (see :func:`_config_entry_row`).
    Filtered by ``domain`` and by the ids Core's own ``type_filter`` match kept
    (``type_matched_ids``, from :func:`_config_entries_prep`) when given, or the
    single entry by ``entry_id`` (``hass.config_entries.async_get_entry``).
    With ``first_enabled``, keep only the first entry Core lists as enabled and
    not ignored, and report whether it is loaded beside the row list mode
    returns. Only a WHOLLY ABSENT ``entry_id`` key (``None``) selects list mode;
    an empty-string ``entry_id`` is a single-entry lookup for a nonexistent id,
    so it returns ``entries: []`` (mirroring ``async_get_entry("")``) rather
    than falling through to list mode and returning the first entry.

    Data minimization: ``entry.data`` (integration credentials) is NEVER read.
    ``options`` is the only credential-bearing surface emitted, so it is passed
    through a BEST-EFFORT resolved-``!secret`` scrub — an options leaf (dict value,
    list item, or scalar whose ``str()`` form) that exactly equals a ``secrets.yaml``
    value becomes ``"**redacted**"`` (``secret_values`` loaded off the loop by
    :func:`_config_entries_prep`). ``subentries`` carries identity fields only
    (``subentry_id`` / ``subentry_type`` / ``title`` / ``unique_id``) and a
    subentry's ``data`` only on request (``include_subentry_data``, for backups),
    under the same scrub as ``options``; a core version without subentries
    degrades to ``[]``.

    The scrub is BEST-EFFORT: a present-but-unreadable ``secrets.yaml`` degrades it
    to a no-op (options emitted unredacted). That degradation is signalled to the
    caller as ``secret_scrub_degraded: true`` (present ONLY when degraded), so an
    agent echoing ``options`` onward can tell an unscrubbed response from a clean
    one rather than trusting redaction that did not run.

    Pure over ``hass``: the blocking ``secrets.yaml`` read is offloaded by the
    async prep, so this stays a synchronous in-memory read.
    """
    entry_id = params.get("entry_id")
    domain = params.get("domain")
    first_enabled = params.get("first_enabled", False)
    if entry_id is not None:
        # Single-entry mode. An empty string is a valid (nonexistent) id — it
        # must NOT fall through to list mode, where a truthiness check would
        # return the first entry for a bogus id.
        entry = _config_entry_by_id(hass, entry_id)
        entries: list[Any] = [entry] if entry is not None else []
    else:
        entries = hass.config_entries.async_entries(
            domain or None,
            include_ignore=not first_enabled,
            include_disabled=not first_enabled,
        )
        if type_matched_ids is not None:
            entries = [e for e in entries if e.entry_id in type_matched_ids]
        if first_enabled:
            entries = entries[:1]
    result: dict[str, Any] = {
        "entries": [
            _config_entry_row(
                e, secret_values, params.get("include_subentry_data", False)
            )
            for e in entries
        ]
    }
    if first_enabled:
        result["loaded"] = bool(entries) and entries[0].state is ConfigEntryState.LOADED
    if secret_scrub_degraded:
        result["secret_scrub_degraded"] = True
    return result


async def _config_entries_prep(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Async pre-step for ``config_entries``: load the secret-scrub set off the loop.

    Unlike ``search`` (which skips the read for an entity-only query),
    ``config_entries`` ALWAYS emits ``options``, so the ``secrets.yaml`` read is
    unconditional. The blocking ``open()`` + ``yaml.safe_load`` runs in the
    executor via :meth:`hass.async_add_executor_job`, keeping
    :func:`_do_config_entries` a pure in-memory read. The ``degraded`` flag (a
    present-but-unreadable ``secrets.yaml``) rides through so the response can signal
    that ``options`` may be unredacted. See :func:`_load_secret_scrub`. A list
    read with ``type_filter`` also resolves the ids Core's type match keeps.
    """
    values, degraded = await hass.async_add_executor_job(_load_secret_scrub, hass)
    extra: dict[str, Any] = {"secret_values": values, "secret_scrub_degraded": degraded}
    type_filter = msg.get("type_filter")
    if type_filter and msg.get("entry_id") is None:
        extra["type_matched_ids"] = await _entry_ids_matching_type(
            hass, type_filter, msg.get("domain")
        )
    return extra


async def _entry_ids_matching_type(
    hass: HomeAssistant, type_filter: list[str], domain: str | None
) -> frozenset[str]:
    """The ids of the entries Core's REST list keeps for ``?type=``.

    Core's own matcher, so an entry whose integration Core cannot find stays in
    unless the filter is ``["helper"]``, as on the REST list. It is private to
    Core; if a release drops it, the import error fails this command and the
    server falls back to its REST read.
    """
    from homeassistant.components.config.config_entries import (
        _async_matching_config_entries_json_fragments,
    )

    fragments = await _async_matching_config_entries_json_fragments(
        hass, type_filter, domain or None
    )
    return frozenset(json.loads(json_bytes(f))["entry_id"] for f in fragments)


def _config_entry_by_id(hass: HomeAssistant, entry_id: str) -> Any:
    """``hass.config_entries.async_get_entry(entry_id)`` guarded (``None`` if absent)."""
    config_entries = getattr(hass, "config_entries", None)
    getter = (
        getattr(config_entries, "async_get_entry", None)
        if config_entries is not None
        else None
    )
    if getter is None:
        return None
    try:
        return getter(entry_id)
    except Exception:  # pragma: no cover - defensive  # noqa: BLE001
        return None


def _config_entry_row(
    entry: Any, secret_values: frozenset[str], include_subentry_data: bool = False
) -> dict[str, Any]:
    """One config entry: Core's API row plus ``unique_id``, ``options``, ``subentries``.

    The base is ``entry.as_json_fragment``, the same bytes Core's
    ``config_entries/get`` and REST entry list send, so every field Core adds
    reaches the caller unchanged; a ``supports_*`` property that raises fails
    Core's own ``config_entries/get`` the same way. Core withholds ``unique_id``
    from every config-entry endpoint.

    ``config_flow_loaded: false`` marks an entry whose integration's config flow
    Core has not loaded: Core's ``supports_options``, ``supports_reconfigure``
    and ``supported_subentry_types`` ask that flow and are ``false`` or empty
    until then. It is not loaded here, since Core skips the integration's
    dependencies when it later starts a flow that is already loaded.
    """
    # Core keeps a row it built before the integration's config flow was loaded.
    entry.clear_state_cache()
    # An ``orjson.Fragment`` exposes no bytes; serializing it yields them.
    row: dict[str, Any] = json.loads(json_bytes(entry.as_json_fragment))
    raw_options = getattr(entry, "options", None)
    options = _plainify(dict(raw_options)) if isinstance(raw_options, Mapping) else {}
    row["unique_id"] = getattr(entry, "unique_id", None)
    row["options"] = _scrub_secret_values(options, secret_values)
    row["subentries"] = _config_subentries(
        entry, secret_values if include_subentry_data else None
    )
    if row["domain"] not in HANDLERS:
        row["config_flow_loaded"] = False
    return row


def _config_subentries(
    entry: Any, data_secret_values: frozenset[str] | None = None
) -> list[dict[str, Any]]:
    """Identity fields of each config subentry; its ``data`` only on request.

    ``data_secret_values`` (the backup capture's opt-in) adds each subentry's
    ``data`` under the same resolved-``!secret`` scrub as ``options``.
    ``entry.subentries`` is a ``MappingProxyType`` keyed by subentry_id in modern
    core; a version without it (``getattr`` -> ``None``) degrades to ``[]``.
    """
    rows = []
    for sub in _mapping_values(getattr(entry, "subentries", None)):
        row = {
            "subentry_id": getattr(sub, "subentry_id", None),
            "subentry_type": getattr(sub, "subentry_type", None),
            "title": getattr(sub, "title", None),
            "unique_id": getattr(sub, "unique_id", None),
        }
        if data_secret_values is not None:
            raw = getattr(sub, "data", None)
            data = _plainify(dict(raw)) if isinstance(raw, Mapping) else {}
            row["data"] = _scrub_secret_values(data, data_secret_values)
        rows.append(row)
    return rows


async def _config_entries(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_config_entries(hass, msg, **await _config_entries_prep(hass, msg))


FLAGS: tuple[str, ...] = (
    # Select the first enabled, non-ignored entry and report whether it is loaded.
    "config_entries_first_enabled",
    # Include scrubbed subentry data on request.
    "config_entries_subentry_data",
    # Apply Core's integration type filter to the entry list.
    "config_entries_type_filter",
)

COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="config_entries",
        schema={
            vol.Exclusive("entry_id", "entry_selection"): vol.Any(str, None),
            vol.Exclusive("first_enabled", "entry_selection"): bool,
            vol.Optional("domain"): vol.Any(str, None),
            vol.Optional("include_subentry_data", default=False): bool,
            vol.Optional("type_filter"): [str],
        },
        handler=_config_entries,
        capability="config_entries",
    ),
)
