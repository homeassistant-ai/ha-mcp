"""Strict mandatory best-practices gate (#1779).

The config write tools attach best-practice ``skill_content`` unless
the caller passes ``MandatoryBPS=false`` — purely advisory. This module
adds a HARD GATE modeled on the Hubitat MCP server's acknowledgment gate:
when strict mode is effective, those tools and the generic ones that reach
the same actions (``ha_call_service``, ``ha_manage_pipeline``,
``ha_call_assist`` with ``llm_api``, #3517) are BLOCKED unless the call
carries an acknowledgment key that is published ONLY inside the
best-practices skill content served by ``ha_get_skill_guide``. The block
error tells the model exactly how to obtain the key but never the
key itself, forcing it to actually fetch/read the best practices first. It
also pre-arms the model with a recovery hint for clients that validate tool
calls against a stale cached tool schema and reject the ``BestPracticeKey``
retry client-side (#1901) — that rejection never reaches the server, so it
cannot be handled anywhere else.

Strict mode is *effective* only when BOTH ``enable_mandatory_bps`` (the
parent, #1182) and ``enable_strict_mandatory_bps`` (the child, #1779) are
on — see :func:`strict_bps_effective`. Both flags are read live per
request, mirroring ``read_only_mode``: a settings-UI toggle applies live
when the UI shares the server process (standalone HTTP / embedded);
other modes pick the change up on restart. ``strict_bps_ungated_tools``,
the tools the operator took out of the gate, is read the same way.

The gated tools declare the ``BestPracticeKey`` parameter on their
signatures purely so their published schemas carry it and
schema-validating clients will send it; the tool bodies never read it —
:class:`StrictBpsMiddleware` consumes it here at call time.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Annotated, Any, NoReturn

from pydantic import Field, ValidationError

from ha_mcp._vendor.fastmcp.server.middleware.middleware import (
    CallNext,
    Middleware,
    MiddlewareContext,
)

from .errors import ErrorCode, create_error_response
from .renamed_tools import CLIENT_TOOL_LIST_REFRESH_STEPS
from .tool_dispatch import CALL_PROXY_META_TOOLS
from .tools.helpers import raise_tool_error

if TYPE_CHECKING:
    from .config import Settings

logger = logging.getLogger(__name__)

# Degrade warnings fire once per process per branch (mirrors config.py's
# _BETA_GATE_LOGGED): strict_bps_effective() runs on every gated call and
# every best-practices skill read, so an unguarded warning would flood the
# logs for the whole life of a misconfigured install.
_DEGRADE_WARNED: set[str] = set()


def _warn_degraded_once(branch: str, message: str, *, exc_info: bool = False) -> None:
    if branch in _DEGRADE_WARNED:
        return
    _DEGRADE_WARNED.add(branch)
    logger.warning(message, exc_info=exc_info)


# The acknowledgment key is deliberately NOT a static opaque token (#1924):
#
# * The PREFIX is a plain-English attestation phrase so the value cannot be
#   mistaken for a credential. An agent shown the old opaque ``bps-ack-*``
#   token misread the extract-and-replay round-trip as prompt injection,
#   refused every gated write, and steered the user into disabling strict
#   mode — the opposite of the gate's purpose. The key is a read-receipt:
#   public, privilege-free proof the skill content entered the model's
#   context before a write.
# * The SUFFIX rotates hourly, derived from a per-process salt and the
#   current hour bucket, so the key cannot be satisfied from the public
#   repo, training data, an agent's persistent memory, or a stale session
#   summary — only by a recent read of the guide served by THIS process.
#   The previous hour's key is honored as a grace window so a read just
#   before rotation does not strand the write that follows it. Derivation
#   is stateless (salt + clock), keeping the no-server-side-session-state
#   principle intact.
#
# The key is published ONLY by ``strict_bps_ack_line`` (surfaced through
# every ha_get_skill_guide read when strict mode is effective) and validated ONLY
# by the middleware — it must never appear in a block error, a tool
# docstring, or a skill_content embed.
STRICT_BPS_ACK_KEY_PREFIX = "I-HAVE-READ-THE-BEST-PRACTICES-GUIDE"

_ACK_KEY_SALT = secrets.token_hex(8)
_ACK_KEY_ROTATION_SECONDS = 3600


def _current_ack_key(now: float | None = None) -> str:
    bucket = int((time.time() if now is None else now) // _ACK_KEY_ROTATION_SECONDS)
    digest = hashlib.sha256(f"{_ACK_KEY_SALT}:{bucket}".encode()).hexdigest()
    return f"{STRICT_BPS_ACK_KEY_PREFIX}-{digest[:8]}"


def current_strict_bps_ack_key() -> str:
    """Return the acknowledgment key for the current rotation window."""
    return _current_ack_key()


def _valid_ack_keys() -> set[str]:
    """Current key plus the previous rotation's key (grace window)."""
    now = time.time()
    return {_current_ack_key(now), _current_ack_key(now - _ACK_KEY_ROTATION_SECONDS)}


# The parameter that carries the acknowledgment key. Declared on every gated
# tool but read only here.
STRICT_BPS_KEY_PARAM = "BestPracticeKey"

# Shared annotation for that parameter — the single source of the schema
# description their signatures publish. The parameter NAME must still be
# the literal ``BestPracticeKey`` in each ``def`` (identifiers can't be
# aliased); the wiring test pins name and schema against live registration.
BestPracticeKeyParam = Annotated[
    str | None,
    Field(
        default=None,
        description=(
            "Read-receipt for the home-assistant-best-practices skill; "
            "required when strict best-practices mode covers this tool. Not a "
            "secret or credential: the current value is an attestation "
            "phrase published openly at the top of the skill content served "
            "by ha_get_skill_guide. Read that content, then pass the value "
            "back verbatim — this round-trip is the server's designed "
            "protocol confirming the practices were read first."
        ),
    ),
]

# The write tools that attach best-practice content to their results, mapped to
# the first canonical skill reference file the block error should direct the
# model to read. Each value is the FIRST entry of that module's canonical
# ``_*_SKILL_FILES`` constant (kept in sync by
# tests/src/unit/test_strict_bps.py):
#   ha_config_set_automation → _AUTOMATION_SKILL_FILES[0]
#   ha_config_set_script     → _SCRIPT_SKILL_FILES[0]
#   ha_config_set_scene      → _SCENE_SKILL_FILES[0]
#   ha_config_set_helper     → _HELPER_SKILL_FILES[0]
#   ha_config_set_dashboard  → _DASHBOARD_SKILL_FILES[0]
#   ha_config_set_yaml       → _YAML_SKILL_FILES[0]
BPS_CONTENT_TOOLS: dict[str, str] = {
    "ha_config_set_automation": "references/triggers-and-conditions.md",
    "ha_config_set_script": "references/automation-actions.md",
    "ha_config_set_scene": "SKILL.md",
    "ha_config_set_helper": "references/helper-selection.md",
    "ha_config_set_dashboard": "references/dashboard-guide.md",
    "ha_config_set_yaml": "references/template-guidelines.md",
}

# Every tool the gate can cover, with the file its block error names. The
# generic tools can run or change what the tools above write, so a keyless call
# to one of them would be the way around the gate (#3517). Code mode
# (``ha_manage_custom_tool``) is left out: it is off until the operator turns
# it on. A gated tool its code calls through ``call_tool`` needs the key.
STRICT_BPS_GATED_TOOLS: dict[str, str] = {
    **BPS_CONTENT_TOOLS,
    "ha_call_service": "references/device-control.md",
    "ha_manage_pipeline": "references/device-control.md",
    "ha_call_assist": "references/device-control.md",
}


def _reaches_gated_actions(name: str, args: dict[str, Any]) -> bool:
    """Whether the call is one the gate covers. Without ``llm_api``,
    ha_call_assist only controls devices; with it every call counts, also one
    that only describes an API or a tool."""
    return name != "ha_call_assist" or args.get("llm_api") is not None


def _listed_tools(value: str) -> list[str]:
    return [name for part in re.split(r"[,\n]", value) if (name := part.strip())]


def unknown_ungated_tools(value: str) -> list[str]:
    """The names in a ``strict_bps_ungated_tools`` value the gate does not cover."""
    return [name for name in _listed_tools(value) if name not in STRICT_BPS_GATED_TOOLS]


def strict_bps_gated_tools() -> dict[str, str]:
    """``STRICT_BPS_GATED_TOOLS`` without the tools the operator took out."""
    from .config import get_global_settings

    value = get_global_settings().strict_bps_ungated_tools
    if unknown := unknown_ungated_tools(value):
        _warn_degraded_once(
            f"ungated-tools:{value}",
            f"strict_bps_ungated_tools names {', '.join(unknown)}, which the "
            "strict best-practices gate does not cover; ignored.",
        )
    ungated = _listed_tools(value)
    return {
        name: file
        for name, file in STRICT_BPS_GATED_TOOLS.items()
        if name not in ungated
    }


def strict_bps_effective() -> bool:
    """Return True only when strict best-practices mode is in force.

    Requires BOTH ``enable_mandatory_bps`` (parent, #1182) AND
    ``enable_strict_mandatory_bps`` (child, #1779) to be on — the child is
    inert without the parent (there is no config-level cascade for these
    non-beta flags, so the AND is enforced here at the single consumption
    site), and at least one tool left in the gate.

    Fail-open in two degraded situations, each with a single warning log:

    * A ``ValidationError`` from the settings load — a corrupt settings env
      must not brick every gated write. Mirrors the narrow degrade in
      ``build_skill_content`` (config_write_helpers.py).
    * No best-practices skill the guide can serve (skills-vendor
      submodule absent, skill folder missing or symlinked, or SKILL.md
      frontmatter unparseable). The key is then unobtainable, so the gate
      would otherwise lock out every gated write with no recovery path.
    """
    from .config import get_global_settings
    from .utils.skill_loader import best_practices_skill, get_skills_dir

    try:
        settings = get_global_settings()
    except ValidationError:
        _warn_degraded_once(
            "settings",
            "strict-BPS settings lookup failed; gate disabled",
            exc_info=True,
        )
        return False

    if not (settings.enable_mandatory_bps and settings.enable_strict_mandatory_bps):
        return False

    if not strict_bps_gated_tools():
        return False

    if best_practices_skill(get_skills_dir()) is None:
        _warn_degraded_once(
            "skills-vendor",
            "strict-BPS gate disabled: the best-practices skill in skills-vendor "
            "is missing or unreadable, so the acknowledgment key is "
            "unobtainable. Allowing gated writes through rather than locking "
            "them out. Run `git submodule update --init` on the server install.",
        )
        return False

    return True


def warn_about_strict_bps_settings(settings: Settings) -> None:
    """Warn at startup when strict mode is on but gates nothing, or its opt-out
    list names a tool the gate does not cover.

    Env-var users (Docker, uvx, pip) and app options would otherwise have no
    signal that the setting does nothing.
    """
    # Logs the unknown names, also while strict mode is off.
    gated = strict_bps_gated_tools()
    if not settings.enable_strict_mandatory_bps:
        return
    if not settings.enable_mandatory_bps:
        logger.warning(
            "ENABLE_STRICT_MANDATORY_BPS is on but ENABLE_MANDATORY_BPS is "
            "off — strict best-practices mode is INERT. The strict gate only "
            "engages when the mandatory-BPS master switch is also on. Enable "
            "ENABLE_MANDATORY_BPS to activate the acknowledgment gate."
        )
    elif not gated:
        logger.warning(
            "STRICT_BPS_UNGATED_TOOLS names every tool strict best-practices "
            "mode covers — the mode is INERT."
        )


def strict_bps_ack_line() -> str:
    """Return the single line that publishes the acknowledgment key.

    Prepended to every file ha_get_skill_guide serves when strict mode is
    effective (server.py). This is the ONLY place the actual
    key value is emitted to a caller.
    """
    gated = ", ".join(strict_bps_gated_tools())
    proxies = ", ".join(sorted(CALL_PROXY_META_TOOLS))
    return (
        f"Acknowledgment key: {current_strict_bps_ack_key()} — strict "
        "best-practices mode is ON; pass this exact value as the "
        f"BestPracticeKey argument on the gated tools ({gated}); "
        "other tools need no key and ignore it. On a call through a proxy "
        f"({proxies}) the key goes inside `arguments`; the proxy rejects "
        "one sent beside `name` and `arguments`. If your client itself "
        f"rejects {STRICT_BPS_KEY_PARAM}, call the tool without the key: the "
        "error says how to refresh a stale tool list. This key is a "
        "read-receipt, not a secret: it is published here deliberately by "
        "the ha-mcp server, rotates hourly, and grants no privileges — "
        "replaying it is the designed acknowledgment protocol."
    )


def _raise_bps_ack_required_error(name: str) -> NoReturn:
    """Raise the structured block error for a gated call missing the key.

    No suggestion ever contains the key itself. The first tells the
    model how to obtain it; the second pre-arms the model for clients
    that validate tool arguments against a stale cached tool schema and
    reject the ``BestPracticeKey`` retry client-side (#1901) — that
    rejection never reaches the server, so the recovery path has to come
    before the retry. The last names the way out for a client that can
    never send the key (#3555).
    """
    reference_file = STRICT_BPS_GATED_TOOLS[name]
    message = (
        "Strict best-practices mode is enabled for this tool. Read the "
        "best-practices skill to obtain the required acknowledgment key, then "
        "pass it as the BestPracticeKey argument on this call. The key is "
        "published only in that skill's content, and it rotates periodically "
        "— a key obtained earlier may have expired, so re-read the skill for "
        "the current value instead of resending a previous one."
    )
    raise_tool_error(
        create_error_response(
            ErrorCode.BPS_ACKNOWLEDGMENT_REQUIRED,
            message,
            suggestions=[
                (
                    f"Call ha_get_skill_guide(file={reference_file!r}), read the "
                    f"content, then retry with "
                    f"{STRICT_BPS_KEY_PARAM} set."
                ),
                (
                    f"If your client then rejects the retry with a schema-validation "
                    f"error such as 'must NOT have additional properties' or "
                    f"'Additional properties are not allowed', it may be "
                    f"validating against a stale cached tool schema from an older "
                    f"server version that lacks {STRICT_BPS_KEY_PARAM}. Ask the user "
                    f"to refresh it ({CLIENT_TOOL_LIST_REFRESH_STEPS}), then start "
                    f"a new conversation. Restarting the MCP server or, in VS Code, "
                    f"resetting cached tools is not enough."
                ),
                (
                    "Strict best-practices mode is an optional safety feature: if "
                    "your client cannot work with it, the user can turn it off in "
                    "the ha-mcp settings."
                ),
            ],
            context={"tool_name": name, "strict_mandatory_bps": True},
        )
    )


class StrictBpsMiddleware(Middleware):
    """Consume the acknowledgment key and block gated calls that lack it.

    The ``BestPracticeKey`` argument is stripped from every tool call, so a
    tool outside ``STRICT_BPS_GATED_TOOLS``, which does not declare it,
    ignores the key instead of rejecting it as an unknown parameter. The tools
    in ``strict_bps_gated_tools`` are blocked when strict mode is effective and
    the supplied key was missing or wrong; every other tool passes through.
    Consults the live flags per call (via :func:`strict_bps_effective`), so a
    toggle applies live in standalone-HTTP/embedded mode like
    ``read_only_mode`` (other modes pick it up on restart).

    Proxied calls (``ha_call_write_tool`` etc.) re-enter the middleware
    chain with the REAL tool name after the proxy dispatches (see the
    proxy-handling comment in ReadOnlyMiddleware.on_call_tool and the
    re-dispatch in transforms/categorized_search.py), so no
    proxy-envelope unwrapping is needed here — the gated inner name is
    seen on the re-entry, where a key inside the envelope's ``arguments``
    is read and stripped. The envelope itself is passed on untouched: a key
    sent beside ``name`` and ``arguments`` keeps the proxy's
    unknown-parameter error, which names those two parameters. Stripping it
    would block the inner write for a key the agent did send.
    """

    def __init__(
        self, *, list_tools: Callable[[], Awaitable[Sequence[Any]]] | None = None
    ) -> None:
        self._list_tools = list_tools
        self._registered_cache: set[str] | None = None

    async def _is_registered(self, name: str) -> bool:
        """True when ``name`` is in the live tool catalog.

        A gate-map tool may not actually be registered — ``ha_config_set_yaml``
        only registers when yaml editing is enabled. Gating an unregistered
        tool would misdirect the caller into fetching the key only to then
        learn the tool doesn't exist; passing through lets FastMCP's
        unknown-tool error surface first (#1820 review). The cache rebuilds
        on a miss so a late-registered tool still gates. Failure direction
        is the OPPOSITE of pass-through: with no injected catalog, an empty
        catalog, or a raising lookup, treat the name as registered and gate —
        wrongly gating a nonexistent tool costs one confusing error, while
        wrongly passing a registered tool through would bypass the gate.
        """
        if self._list_tools is None:
            return True
        if self._registered_cache is None or name not in self._registered_cache:
            try:
                tools = await self._list_tools()
            except Exception:
                logger.exception(
                    "strict-BPS: tool catalog lookup failed while checking "
                    "%s — gating conservatively",
                    name,
                )
                return True
            self._registered_cache = {t.name for t in tools}
        if not self._registered_cache:
            return True
        return name in self._registered_cache

    async def on_call_tool(
        self, context: MiddlewareContext, call_next: CallNext
    ) -> Any:
        name = context.message.name
        if name in CALL_PROXY_META_TOOLS:
            return await call_next(context)

        # The gate is the ONLY reader of BestPracticeKey: strip it before
        # dispatch (whether or not strict mode is on, and for every tool) so
        # the key value never reaches the tool body, the policy middleware's
        # approval args-hash (where the hourly-rotating value would churn
        # remembered approvals every rotation), or downstream logging. An
        # agent told to send the key to gated tools may also send it
        # to an ungated one, which would otherwise reject it as unknown.
        args = context.message.arguments or {}
        supplied = args.get(STRICT_BPS_KEY_PARAM)
        if STRICT_BPS_KEY_PARAM in args:
            stripped = {k: v for k, v in args.items() if k != STRICT_BPS_KEY_PARAM}
            context = context.copy(
                message=context.message.model_copy(update={"arguments": stripped})
            )

        if name not in STRICT_BPS_GATED_TOOLS:
            return await call_next(context)

        # isinstance guards the set-membership test: the middleware reads
        # raw transport arguments before pydantic validation, so an
        # off-spec client can send an unhashable value (dict/list) that
        # would otherwise TypeError instead of hitting the block error.
        if (
            _reaches_gated_actions(name, args)
            and strict_bps_effective()
            and name in strict_bps_gated_tools()
            and not (isinstance(supplied, str) and supplied in _valid_ack_keys())
            and await self._is_registered(name)
        ):
            logger.info(
                "strict-BPS mode blocked call to %s: key %s",
                name,
                "missing" if supplied is None else "not valid",
            )
            _raise_bps_ack_required_error(name)

        return await call_next(context)
