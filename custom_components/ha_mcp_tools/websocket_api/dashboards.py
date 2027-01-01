"""The ``dashboards`` read command and the ``dashboard_edit`` handler."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components.lovelace.const import MODE_STORAGE, MODE_YAML
from homeassistant.core import HomeAssistant

from ..component_command import ComponentCommand
from .registry import _plainify

_LOGGER = logging.getLogger(__package__)

# =============================================================================
# ha_mcp_tools/dashboards
# =============================================================================
# What LovelaceConfig.mode returns.
_LOVELACE_MODE_STORAGE = MODE_STORAGE
_LOVELACE_MODE_YAML = MODE_YAML


def _do_dashboards(
    hass: HomeAssistant,
    params: dict[str, Any],
    *,
    prepped: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return Lovelace dashboards read in-process (``list``/``get``/``search``/``docs``).

    Pure assembler over the plain dicts :func:`_dashboards_prep` loads off the
    event loop — every Store load (``async_load``) happens in the prep, so this
    function only shapes / walks already-materialized config. ``available`` is
    ``False`` when the lovelace integration is not set up (no ``LOVELACE_DATA``).

    YAML-mode dashboard bodies are NEVER emitted (``get`` returns a ``yaml_excluded``
    status; ``search``/``docs`` skip them) — their config may carry resolved ``!secret``
    plaintext.
    """
    mode = params.get("mode", "list")
    prepped = prepped or {}
    if not prepped.get("available"):
        result: dict[str, Any] = {"mode": mode, "available": False}
        if mode == "list":
            result["dashboards"] = []
        elif mode == "search":
            result["document_matches"] = []
        elif mode == "docs":
            result["docs"] = []
        return result

    if mode == "get":
        return {
            "mode": "get",
            "available": True,
            "status": prepped.get("status"),
            "url_path": prepped.get("url_path"),
            "config": prepped.get("config"),
        }
    if mode == "docs":
        return {
            "mode": "docs",
            "available": True,
            "docs": [
                {"url_path": doc.get("url_path"), "config": doc.get("config")}
                for doc in prepped.get("docs") or []
            ],
            "load_failed": prepped.get("load_failed", 0),
        }
    if mode == "search":
        query_lower = (params.get("query") or "").strip().lower()
        return {
            "mode": "search",
            "available": True,
            # The whole-document per-dashboard verdicts and counters the
            # server's ha_search dashboard bucket reads (issue #2008).
            "document_matches": dashboard_document_matches(
                prepped.get("docs") or [], query_lower
            ),
            "yaml_skipped": prepped.get("yaml_skipped", 0),
            "load_failed": prepped.get("load_failed", 0),
        }
    listing: dict[str, Any] = {
        "mode": "list",
        "available": True,
        "dashboards": prepped.get("rows") or [],
    }
    update_fields = prepped.get("update_fields")
    if update_fields is not None:
        listing["update_fields"] = update_fields
    return listing


async def _dashboards_prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Async pre-step for ``dashboards``: do ALL the Store loading off the loop.

    Reaching ``hass.data[LOVELACE_DATA].dashboards`` is a pure in-memory read, but
    loading a dashboard's config (``LovelaceConfig.async_load``) awaits a Store
    read, so every mode's loading lives here and :func:`_do_dashboards` gets plain
    dicts. Returns ``{"prepped": {...}}`` with ``available=False`` when lovelace is
    not set up.
    """
    mode = msg.get("mode", "list")
    dashboards_map = _lovelace_dashboards_map(hass)
    if dashboards_map is None:
        return {"prepped": {"available": False}}

    prepped: dict[str, Any] = {"available": True}
    if mode == "get":
        prepped.update(await _dashboard_get_config(dashboards_map, msg.get("url_path")))
    elif mode in ("search", "docs"):
        (
            prepped["docs"],
            prepped["yaml_skipped"],
            prepped["load_failed"],
        ) = await _dashboard_search_docs(dashboards_map, force=mode == "docs")
    else:
        prepped["rows"] = _dashboard_list_rows(dashboards_map)
        prepped["update_fields"] = _dashboard_update_fields()
    return {"prepped": prepped}


def _dashboard_update_fields() -> list[str] | None:
    """The keys Core's ``lovelace/dashboards/update`` schema accepts, so a restore
    sends back exactly the settings Core lets it change; ``None`` if unreadable."""
    try:
        from homeassistant.components.lovelace.const import (
            STORAGE_DASHBOARD_UPDATE_FIELDS,
        )
    except ImportError:  # pragma: no cover - defensive; core drift
        return None
    return [str(getattr(key, "schema", key)) for key in STORAGE_DASHBOARD_UPDATE_FIELDS]


def _lovelace_dashboards_map(hass: HomeAssistant) -> Mapping[Any, Any] | None:
    """The ``{url_path|None: LovelaceConfig}`` map, or ``None`` if lovelace is absent."""
    container = _lovelace_container(hass)
    if container is None:
        return None
    dashboards = getattr(container, "dashboards", None)
    if dashboards is None and isinstance(container, Mapping):
        dashboards = container.get("dashboards")
    return dashboards if isinstance(dashboards, Mapping) else None


def _lovelace_container(hass: HomeAssistant) -> Any:
    """``hass.data[LOVELACE_DATA]``, or ``None`` if lovelace is absent.

    Core drift degrades to ``None`` (the server keeps its legacy path) rather
    than raising.
    """
    try:
        from homeassistant.components.lovelace import LOVELACE_DATA
    except ImportError:  # pragma: no cover - defensive; core drift
        return None
    data = getattr(hass, "data", None)
    if not isinstance(data, Mapping):
        return None
    return data.get(LOVELACE_DATA)


def _dashboard_list_rows(dashboards_map: Mapping[Any, Any]) -> list[dict[str, Any]]:
    """One metadata row per non-default dashboard, tagged with ``mode``.

    Each row is the dashboard's ``LovelaceConfig.config``, as Core's own
    ``lovelace/dashboards/list`` sends it, plus ``mode`` so the server can
    exclude YAML dashboards. The default dashboard (``url_path`` key ``None``)
    is omitted — the legacy list omits it too and the server special-cases the
    built-in dashboard as always-existing; ``get`` mode resolves ``None`` to
    that default instead.
    """
    rows: list[dict[str, Any]] = []
    for url_path, dash in dashboards_map.items():
        if url_path is None:
            continue
        config = getattr(dash, "config", None)
        row: dict[str, Any] = dict(config) if isinstance(config, Mapping) else {}
        # The dict key is the authoritative url_path (the metadata may lack it).
        row["url_path"] = url_path
        row["mode"] = _dashboard_mode(dash)
        rows.append(row)
    return rows


def _is_config_not_found(err: BaseException) -> bool:
    """Whether ``err`` is Core's lovelace ``ConfigNotFound`` (False if core drift moved it)."""
    try:
        from homeassistant.components.lovelace.const import ConfigNotFound
    except ImportError:  # pragma: no cover - defensive; core drift
        return False
    return isinstance(err, ConfigNotFound)


async def _dashboard_get_config(
    dashboards_map: Mapping[Any, Any], url_path: Any
) -> dict[str, Any]:
    """Load one dashboard's config body; ``status`` names the outcome.

    ``url_path`` ``None``/absent resolves to the default dashboard. A YAML-mode
    dashboard returns ``status="yaml_excluded"`` with no body (its config may
    carry resolved ``!secret`` plaintext — storage-only emission). A dashboard
    with no saved config (Core's ``ConfigNotFound``) returns
    ``status="no_config"``. A missing dashboard or another load error returns
    ``status="not_found"``. Storage freshness is safe: ``LovelaceStorage.async_save``
    mutates the in-memory object synchronously, so this read never lags a save
    (audit-verified).
    """
    dash = dashboards_map.get(url_path)
    resolved = getattr(dash, "url_path", None) if dash is not None else url_path
    if dash is None:
        return {"status": "not_found", "url_path": url_path, "config": None}
    if _dashboard_mode(dash) == _LOVELACE_MODE_YAML:
        return {"status": "yaml_excluded", "url_path": resolved, "config": None}
    loader = getattr(dash, "async_load", None)
    if not callable(loader):
        return {"status": "not_found", "url_path": resolved, "config": None}
    try:
        config = await loader(False)
    except Exception as err:  # any other load failure degrades to not_found (fail-soft)
        if _is_config_not_found(err):
            return {"status": "no_config", "url_path": resolved, "config": None}
        _LOGGER.warning("Loading dashboard %s failed", resolved, exc_info=True)
        return {"status": "not_found", "url_path": resolved, "config": None}
    if not isinstance(config, dict):
        return {"status": "not_found", "url_path": resolved, "config": None}
    return {"status": "ok", "url_path": resolved, "config": _plainify(config)}


async def _dashboard_search_docs(
    dashboards_map: Mapping[Any, Any], *, force: bool = False
) -> tuple[list[dict[str, Any]], int, int]:
    """Load every STORAGE dashboard's config for ``search`` and ``docs``.

    ``force`` bypasses Lovelace's config cache, as the server's card search
    (``docs``) promises fresh config like its per-dashboard reads.

    Only storage dashboards are loaded — YAML bodies are never searched/emitted.
    Returns ``(docs, yaml_skipped, load_failed)``.

    ``docs`` are ``[{url_path, title, registry_title, config}, ...]`` plain
    dicts: ``title`` is the config body's, ``registry_title`` the list-row
    metadata title ``document_matches`` emits (falling back to ``title``).

    ``yaml_skipped`` counts the YAML-mode entries this walk never reads,
    INCLUDING a default dashboard forced to YAML (``lovelace: mode: yaml``),
    which has no ``list`` row for the server to count. The server's ha_search
    treats a non-zero count as its fall-back-to-legacy signal, since its legacy
    walk DOES read YAML bodies and coverage must not depend on which path
    served (issue #2008 review).

    ``load_failed`` counts storage dashboards whose config load raised or
    returned a non-dict — real gaps the caller must surface as partial rather
    than fail-soft into a clean-looking result. A ``ConfigNotFound`` load is a
    clean skip, not a failure: an auto-generated (never taken control of)
    dashboard has no stored config to scan. If core drift breaks the guarded
    ``ConfigNotFound`` import, those loads degrade to ``load_failed`` —
    over-reported as partial, never silent.
    """
    docs: list[dict[str, Any]] = []
    yaml_skipped = 0
    load_failed = 0
    for url_path, dash in dashboards_map.items():
        if _dashboard_mode(dash) == _LOVELACE_MODE_YAML:
            yaml_skipped += 1
            continue
        if _dashboard_mode(dash) != _LOVELACE_MODE_STORAGE:
            continue
        loader = getattr(dash, "async_load", None)
        if not callable(loader):
            continue
        try:
            config = await loader(force)
        except Exception as err:  # noqa: BLE001
            if _is_config_not_found(err):
                # Auto-generated dashboard: nothing stored, nothing to scan.
                continue
            load_failed += 1
            continue
        if not isinstance(config, dict):
            load_failed += 1
            continue
        meta = getattr(dash, "config", None)
        registry_title = meta.get("title") if isinstance(meta, Mapping) else None
        title = config.get("title")
        docs.append(
            {
                "url_path": url_path,
                "title": str(title) if title is not None else None,
                "registry_title": (
                    str(registry_title) if registry_title is not None else None
                ),
                "config": config,
            }
        )
    return docs, yaml_skipped, load_failed


def _dashboard_mode(dash: Any) -> str | None:
    """A dashboard's ``mode`` (``storage``/``yaml``), guarded against core drift."""
    mode = getattr(dash, "mode", None)
    return str(mode) if isinstance(mode, str) else None


def dashboard_document_matches(
    docs: list[dict[str, Any]], query_lower: str
) -> list[dict[str, Any]]:
    """Per-dashboard whole-document verdicts: ``[{url_path, title}, ...]``.

    One entry per doc whose ENTIRE config contains ``query_lower`` — the
    coverage the server's legacy ``_search_in_dict`` walk provides (view
    titles, dashboard-level keys, every leaf). ``title`` is the registry
    metadata's (falling back to the body's) — what the legacy ha_search
    bucket records carry. An empty query matches nothing. Bounded by the
    dashboard count, so no cap/truncation applies.
    """
    if not query_lower:
        return []
    return [
        {
            "url_path": doc.get("url_path"),
            "title": doc.get("registry_title") or doc.get("title"),
        }
        for doc in docs
        if _doc_contains(doc.get("config"), query_lower)
    ]


def _doc_contains(data: Any, query_lower: str) -> bool:
    """Case-insensitive substring test over keys and every leaf of a config.

    Port of the server's ``_search_in_dict_exact`` (keys + ``str()`` of every
    non-None leaf) so the component-served verdict matches the legacy walk's,
    leaf for leaf; iterative, so a config of any depth is read in full.
    """
    pending = [data]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if any(query_lower in str(key).lower() for key in node):
                return True
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
        elif node is not None and query_lower in str(node).lower():
            return True
    return False


async def _dashboard_edit(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    from ..dashboard_edit import async_edit_dashboard

    return await async_edit_dashboard(hass, msg)


async def _dashboards(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_dashboards(hass, msg, **await _dashboards_prep(hass, msg))


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="dashboards",
        schema={
            vol.Optional("mode", default="list"): vol.In(
                ("list", "get", "search", "docs")
            ),
            vol.Optional("url_path"): vol.Any(str, None),
            vol.Optional("query"): vol.Any(str, None),
        },
        handler=_dashboards,
    ),
    ComponentCommand(
        name="dashboard_edit",
        schema={
            vol.Optional("url_path"): vol.Any(str, None),
            vol.Optional("expected_hash"): vol.Any(str, None),
            vol.Optional("config"): dict,
            vol.Optional("patch"): list,
            vol.Optional("take_control"): bool,
            vol.Optional("card_check_hold_minutes"): vol.All(
                int, vol.Range(min=0, max=60)
            ),
            vol.Optional("check_cards"): bool,
        },
        handler=_dashboard_edit,
    ),
)
