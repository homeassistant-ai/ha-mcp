"""Tool enable/disable/pin + LLM-API-exposure route handlers.

Factory returning the ``get_tools`` / ``save_tools`` handlers. The
handlers are module-level (own C901 budget); ``build_tools_handlers``
binds ``server`` into request-only wrappers. Persistence goes through the
``_persistence`` leaf module and the tool list through ``_tools_meta``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from .._version import is_embedded
from ..errors import ErrorCode, create_error_response
from ..llm_exposure import LLM_API_CONFIG_KEY
from ..transforms import DEFAULT_PINNED_TOOLS
from ..utils.config_write_lock import config_write_guard
from . import _persistence
from ._handlers_backups import _bad_request
from ._handlers_server import saved_settings
from ._tools_meta import (
    _VALID_STATES,
    BPS_MANDATORY_TOOLS,
    MANDATORY_TOOLS,
    _get_tool_metadata,
    effective_mandatory_tools,
    gate_is_beta,
    ignored_disabled_tools,
    tool_config_warnings,
)

if TYPE_CHECKING:
    from ..config import Settings
    from ..server import HomeAssistantSmartMCPServer

logger = logging.getLogger(__name__)


def _coerce_tool_states(raw_states: dict[str, Any]) -> dict[str, str]:
    """Keep only str→valid-state entries from the posted states map."""
    states: dict[str, str] = {}
    for name, state in raw_states.items():
        if not isinstance(name, str) or not isinstance(state, str):
            continue
        if state not in _VALID_STATES:
            continue
        states[name] = state
    return states


def _coerce_llm_overrides(raw_llm_api: dict[str, Any]) -> dict[str, bool]:
    """Keep only str→bool entries from the posted llm_api overrides map."""
    return {
        name: value
        for name, value in raw_llm_api.items()
        if isinstance(name, str) and isinstance(value, bool)
    }


def _non_default_states(tool_states: dict[str, str]) -> dict[str, str]:
    """The states that differ from their tool's default.

    ``tools_payload`` adds the default pins to its response and the JS posts
    them back verbatim: compared as they are, every first save would look like
    a states change (#1745).
    """
    return {
        name: state
        for name, state in tool_states.items()
        if state != ("pinned" if name in DEFAULT_PINNED_TOOLS else "enabled")
    }


async def _saved_settings_or_none(
    server: HomeAssistantSmartMCPServer | None,
) -> tuple[Settings | None, list[str]]:
    """The settings as saved, or ``None`` when they cannot be read."""
    try:
        return await saved_settings(server)
    except Exception:
        logger.exception("Failed to read the saved settings for the Tools tab")
        return None, []


def _bps_locked_tools(settings: Settings | None) -> list[str]:
    """BPS-dependent tools locked enabled under ``settings`` (#1886).

    ``ha_get_skill_guide`` may only be disabled while strict
    best-practices mode is off — the strict gate publishes its
    acknowledgment key exclusively through that tool, so disabling it in
    strict mode would lock out every gated write. Regular (non-strict)
    mandatory BPS attaches skill content server-side and does not need
    the tool. Unreadable settings lock rather than unlock: a
    wrongly locked row costs an explanatory note, while a wrongly
    unlocked one lets a save through that ``apply_tool_visibility``
    would strip at startup anyway.
    """
    if settings is None:
        return sorted(BPS_MANDATORY_TOOLS)
    return sorted(BPS_MANDATORY_TOOLS & effective_mandatory_tools(settings))


def _stub_gate_is_beta(tool: dict[str, Any]) -> bool:
    """Whether a tools-payload row is a stub gated by a BETA feature flag.

    ``_render_stub`` stamps ``disabled_by_beta``, but the sidecar serves
    rows from ``tool_metadata.json``, which an older build may have written
    without the field. Fall back to the flag registry rather than treating
    a missing field as "not beta" — that would silently flip a beta stub's
    LLM-API exposure from hidden to exposed on a stale cache.
    """
    gate = tool.get("disabled_by")
    if not gate:
        return False
    declared = tool.get("disabled_by_beta")
    if declared is None:
        return gate_is_beta(str(gate))
    return bool(declared)


def _ignored_disable_diagnostics(
    config: dict[str, Any], settings: Settings | None
) -> dict[str, Any]:
    """The stored disables that are ignored, and why; ``None`` without settings."""
    if settings is None:
        return {"ignored_disabled_tools": None, "tool_config_warnings": None}
    return {
        "ignored_disabled_tools": ignored_disabled_tools(config, settings),
        "tool_config_warnings": tool_config_warnings(config, settings),
    }


async def tools_payload(
    server: HomeAssistantSmartMCPServer | None,
) -> dict[str, Any]:
    """The Tools tab's answer, which the developer tool returns as well."""
    if server is not None:
        tools = await _get_tool_metadata(server)
    else:
        tools = _persistence.load_tool_metadata_cache()
        if not tools:
            # The sidecar's main failure mode (and the most common
            # reason a user lands on a perpetually-loading settings
            # page) is that the parent stdio process didn't write
            # the metadata cache before the sidecar served its
            # first tools request. Log loudly to the sidecar log
            # so post-mortem is one ``cat ~/.ha-mcp/sidecar.log``
            # away. The JS shows a matching diagnostic to the user.
            logger.warning(
                "tool metadata cache is empty or missing at %s — "
                "the parent stdio process likely did not dump it. "
                "Check the MCP-client log for 'Failed to dump tool "
                "metadata cache' from ha_mcp.__main__.",
                _persistence._get_tool_metadata_cache_path(),
            )
    config = _persistence.effective_tool_config()
    states = config.get("tools", {})
    pinned = _persistence.env_pinned_tools()
    for name in DEFAULT_PINNED_TOOLS:
        if name not in states:
            states[name] = "pinned"
    # Mixed read/write tools that stay enabled in Read Only Mode
    # (their write actions are blocked at call time instead). The JS
    # uses this to keep their toggles live while force-disabling the
    # other write-capable tools' rows when the mode is on.
    # Conversation-agent LLM API exposure (#1745): effective value per
    # tool (override else default) so the UI toggle renders the truth,
    # plus the raw overrides so it can tell "user-set" from "default".
    from ..llm_exposure import effective_llm_api_exposed, load_llm_api_overrides
    from ..read_only import READ_ONLY_EXEMPT_TOOLS

    llm_overrides = load_llm_api_overrides()
    # Feature-gated stub rows carry their primary tag but NOT the "beta"
    # tag the registered tool declares (_render_stub renders from
    # FEATURE_GATED_TOOLS metadata, whose tags are never empty) — append
    # it for BETA-gated stubs so the toggle renders hidden-by-default,
    # matching what the stamp will say once the flag turns the real tool
    # on. (Review finding: a previous `or`-fallback here was dead code, so
    # beta stubs rendered as exposed.) Gated no longer implies beta —
    # ha_manage_security_policy (#2148) is gated by a non-beta safety
    # toggle and declares no "beta" tag, so its stub must not gain one
    # either or the two renderings would disagree.
    llm_effective = {
        t["name"]: effective_llm_api_exposed(
            t["name"],
            [*(t.get("tags") or []), *(["beta"] if _stub_gate_is_beta(t) else [])],
            llm_overrides,
        )
        for t in tools
    }

    settings, warnings = await _saved_settings_or_none(server)
    return {
        "tools": tools,
        "states": states,
        "env_pinned": pinned,
        **_ignored_disable_diagnostics(config, settings),
        "read_only_exempt": sorted(READ_ONLY_EXEMPT_TOOLS),
        "llm_api": llm_effective,
        "llm_api_overrides": llm_overrides,
        # LLM API exposure is registered by the ha_mcp_tools custom
        # component (in-process/embedded server). On the add-on,
        # Docker, or standalone server nothing consumes it, so the UI
        # hides the per-tool "LLM API" toggle rather than showing a
        # no-op control.
        "llm_api_available": is_embedded(),
        # BPS-dependent tools whose rows the UI must lock enabled
        # while strict best-practices mode is on (#1886).
        "bps_locked_tools": _bps_locked_tools(settings),
        **({"warnings": warnings} if warnings else {}),
    }


def _refusal(message: str, suggestion: str, rejected: list[str]) -> JSONResponse:
    return JSONResponse(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            message,
            suggestions=[suggestion],
            context={"rejected": rejected},
        ),
        status_code=409,
    )


async def _save_tools(
    server: HomeAssistantSmartMCPServer | None, request: Request
) -> JSONResponse:
    """Parse the Tools tab's save for ``apply_tool_config``."""
    try:
        body = await request.json()
    except ValueError, TypeError:
        return JSONResponse(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_JSON,
                "Invalid JSON body",
                suggestions=["Ensure the request body is valid JSON"],
            ),
            status_code=400,
        )

    # A valid-JSON-but-non-object payload (`null`, `[]`, `42`, `"x"`)
    # would otherwise blow up on body.get below as a 500 Internal
    # Server Error — convert to a structured 400 instead.
    if not isinstance(body, dict):
        return _bad_request("Request body must be a JSON object")
    raw_states = body.get("states", {})
    if not isinstance(raw_states, dict):
        return _bad_request(
            "'states' must be an object mapping tool names to state values"
        )
    raw_llm_api = body.get("llm_api", {})
    if not isinstance(raw_llm_api, dict):
        return _bad_request(
            "'llm_api' must be an object mapping tool names to booleans"
        )

    # Serialize the load-modify-save against the developer tool (set_tool
    # runs its RMW in a worker thread, in parallel with this loop) AND
    # against other processes (the stdio sidecar runs this same handler in
    # its own process) so neither loses the other's update.
    async with config_write_guard():
        # Read under the lock: a save this one waited for may turn strict mode on.
        settings, stale = await _saved_settings_or_none(server)
        return apply_tool_config(
            settings,
            stale,
            _coerce_tool_states(raw_states),
            _coerce_llm_overrides(raw_llm_api),
        )


def _refuse_mandatory_disable(
    settings: Settings | None,
    stale: list[str],
    states: dict[str, str],
    prior: dict[str, str],
) -> JSONResponse | None:
    """Refuse to switch off a tool that the next start would keep on.

    Only a *change to* "disabled" is refused: a disable that is already stored
    (reachable via a hand-edited tool_config.json) can be sent back, and
    ``apply_tool_visibility`` ignores it with a warning at startup.
    """
    newly_disabled = {
        name
        for name, state in states.items()
        if state == "disabled" and prior.get(name) != "disabled"
    }
    bps_locked = sorted(newly_disabled.intersection(_bps_locked_tools(settings)))
    if bps_locked:
        message = (
            f"Refusing to disable {', '.join(bps_locked)} while "
            "strict best-practices mode "
            "(enable_strict_mandatory_bps) is on — strict mode "
            "publishes its acknowledgment key only through that "
            "tool, so disabling it would block every gated write."
        )
        return _refusal(
            # Strict mode may be saved as off since the last start.
            " ".join([message, *stale]),
            "Turn off 'Strict best-practices mode' in the Server "
            "Settings tab first, then disable the tool.",
            bps_locked,
        )
    mandatory = sorted(newly_disabled & MANDATORY_TOOLS)
    if mandatory:
        return _refusal(
            f"Refusing to disable {', '.join(mandatory)}: a mandatory tool "
            "is always kept enabled.",
            "Leave the mandatory tools enabled.",
            mandatory,
        )
    return None


def _refuse_hiding_the_guide(
    settings: Settings | None,
    stale: list[str],
    llm_api: dict[str, bool],
    prior: dict[str, bool],
) -> JSONResponse | None:
    """Refuse to hide the strict-mode guide from conversation agents, which
    ``effective_llm_api_exposed`` would ignore. One hidden before is sent back
    with every page save, so only a change is refused."""
    hidden = [
        name
        for name in _bps_locked_tools(settings)
        if llm_api.get(name) is False and prior.get(name) is not False
    ]
    if not hidden:
        return None
    message = (
        f"Refusing to hide {', '.join(hidden)} from conversation agents while "
        "strict best-practices mode (enable_strict_mandatory_bps) is on — an "
        "agent gets the key for the gated tools only through that tool."
    )
    return _refusal(
        " ".join([message, *stale]),
        "Turn off 'Strict best-practices mode' in the Server Settings tab "
        "first, then hide the tool.",
        hidden,
    )


def apply_tool_config(
    settings: Settings | None,
    stale: list[str],
    states: dict[str, str],
    llm_api: dict[str, bool],
    *,
    merge: bool = False,
) -> JSONResponse:
    """Check and persist tool states and LLM API exposure overrides.

    Shared by the settings page and the developer tool, so env-pinned and
    mandatory tools follow the same rules in both. The page sends the whole
    maps; with ``merge``, tools that are not named keep what is stored. The
    caller holds both config write locks and has read ``settings`` and
    ``stale``, the answer of ``saved_settings``, under the in-process one.
    """
    # DISABLED_TOOLS / PINNED_TOOLS are operator-level constraints that cannot
    # be overridden here. Accept a no-op re-send: the JS posts the whole
    # ``toolStates`` map, env-pinned rows included.
    env_pinned = _persistence.env_pinned_tools()
    rejected = [n for n, state in states.items() if env_pinned.get(n, state) != state]
    if rejected:
        return _refusal(
            f"Refusing to flip env-pinned tools: {', '.join(rejected)}. "
            "Unset DISABLED_TOOLS / PINNED_TOOLS first.",
            "Unset the DISABLED_TOOLS / PINNED_TOOLS environment "
            "variables (or remove them from your App (add-on)/Docker "
            "config), then restart to edit these tools.",
            rejected,
        )

    config = _persistence.load_tool_config()
    stored = config.get("tools") or {}
    # Drop the sent env-pinned entries so the env vars stay the single source
    # of truth — writing them to tool_config.json would let a future env-var
    # unset leave the old env-pinned values mis-applied as user-set state.
    states = {n: state for n, state in states.items() if n not in env_pinned}
    prior = {n: state for n, state in stored.items() if n not in env_pinned}
    stored_llm_api = config.get(LLM_API_CONFIG_KEY) or {}
    if merge:
        states = {**prior, **states}
        llm_api = {**stored_llm_api, **llm_api}
    refusal = _refuse_mandatory_disable(
        settings, stale, states, prior
    ) or _refuse_hiding_the_guide(settings, stale, llm_api, stored_llm_api)
    if refusal is not None:
        return refusal

    # The enable/disable/pin half still needs a restart to apply
    # (visibility is wired at server build); the LLM-API exposure half
    # applies live (stamped per tools/list). Only demand a restart when
    # the half that needs one actually changed.
    states_changed = _non_default_states(prior) != _non_default_states(states)
    # A merge also keeps what a person stored before the env var pinned the tool.
    config["tools"] = {**stored, **states} if merge else states
    # Sparse (#1745): tools the user never flipped keep tracking their
    # (deny-by-default for beta/dev/restart) defaults across releases.
    config[LLM_API_CONFIG_KEY] = llm_api
    if not _persistence.save_tool_config(config):
        return JSONResponse(
            create_error_response(
                ErrorCode.INTERNAL_ERROR,
                "Failed to persist tool config to disk",
                suggestions=[
                    "Set HA_MCP_CONFIG_DIR to a writable path "
                    + "(read-only filesystem?)",
                    "Check the server logs for the underlying OSError",
                ],
            ),
            status_code=500,
        )

    stored_states = list(states.values())
    logger.info(
        "Saved tool config (%s): %d disabled, %d pinned, %d LLM-API overrides",
        "restart required to apply"
        if states_changed
        else "LLM-API exposure applies live",
        stored_states.count("disabled"),
        stored_states.count("pinned"),
        len(llm_api),
    )

    # Same response shape as ``_save_feature_flags`` and
    # ``_save_backup_config``: every save endpoint returns
    # ``{success, applied, mode, restart_required}`` so the JS can
    # branch on a single field and BroadcastChannel listeners in
    # other tabs can react uniformly. Tool config writes only ever
    # land in the on-disk JSON (no Supervisor round-trip), hence
    # ``mode="file"`` regardless of addon/standalone deployment.
    return JSONResponse(
        {
            "success": True,
            "applied": states,
            "llm_api_applied": llm_api,
            "mode": "file",
            "restart_required": states_changed,
        }
    )


def build_tools_handlers(server: HomeAssistantSmartMCPServer | None) -> dict[str, Any]:
    """Construct the tool enable/disable/pin + LLM-API route handlers."""

    async def get_tools(_: Request) -> JSONResponse:
        return JSONResponse(await tools_payload(server))

    async def save_tools(request: Request) -> JSONResponse:
        return await _save_tools(server, request)

    return {"get_tools": get_tools, "save_tools": save_tools}
