"""Errors for an automation or script Home Assistant rejected.

Core's own text leads every rejection, behind a prefix naming the kind; this module
only names the section that failed and adds suggestions. Closest matches for
an unknown trigger or condition key come from the platforms the running Core
registered (the component's ``describe``, else the first event of Core's
``trigger_platforms/subscribe`` / ``condition_platforms/subscribe``), never
from a list kept here.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
from typing import Any, Literal, NoReturn, cast

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.websockets.exceptions import ConnectionClosed

from ..client.exceptions import ConfigRejected
from ..client.rest_client import HomeAssistantAPIError, HomeAssistantError
from ..client.websocket_client import get_websocket_client
from ..client_error_responses import core_validation_errors
from ..error_wording import (
    config_key_malformed,
    config_view_rejection,
    invalid_platform_key,
    rejected_key,
    unexpected_condition_value,
    variables_not_a_mapping,
)
from ..errors import ErrorCode, create_error_response
from .component_automation import automation_describe
from .helpers import bp_warnings_suggestion, raise_tool_error
from .no_component import no_component_only

logger = logging.getLogger(__name__)


# Bounds the wait for a platform subscription's first event, which Core sends
# right after the subscription result.
DESCRIPTIONS_TIMEOUT_S = 5.0


def section_from_status(status: str | None) -> str | None:
    """The config section a component ``validate`` status names."""
    return (
        status.removeprefix("failed_")
        if status and status.startswith("failed_")
        else None
    )


def verdict_errors(verdict: dict[str, Any]) -> dict[str, Any]:
    """``{"errors": [...]}`` from a component ``validate`` verdict that lists
    Core's located errors; empty otherwise."""
    errors = verdict.get("errors")
    return {"errors": errors} if isinstance(errors, list) else {}


def core_rejection_text(exc: HomeAssistantAPIError) -> str | None:
    """What Core's config editor refused a write with, or its config view's verdict
    ("Key malformed: " / "Message malformed: ") from a 400; None for any other
    error or 400 body."""
    if isinstance(exc, ConfigRejected):
        return str(exc)
    if exc.status_code != 400 or not isinstance(exc.response_data, dict):
        return None
    message = exc.response_data.get("message")
    if isinstance(message, str) and config_view_rejection(message):
        return message
    return None


async def failed_section_from_core(
    client: Any, config: dict[str, Any], domain: str = "automation"
) -> str | None:
    """Name the failed section with Core's ``validate_config``; best effort.

    A script's ``sequence`` is checked as ``actions``. When every section Core
    checks is valid, the root schema (or the blueprint) is what failed.
    """
    sections = {}
    if domain == "script":
        if config.get("sequence") is not None:
            sections["actions"] = config["sequence"]
    else:
        for plural, singular in (
            ("triggers", "trigger"),
            ("conditions", "condition"),
            ("actions", "action"),
        ):
            value = config.get(plural, config.get(singular))
            if value is not None:
                sections[plural] = value
    if sections:
        try:
            verdicts = await client.run_ws_command(
                {"type": "validate_config", **sections}
            )
        except HomeAssistantError as exc:
            logger.debug("validate_config gave no verdict: %s", exc)
            return None
        for section in sections:
            if (verdicts.get(section) or {}).get("valid") is False:
                return "sequence" if domain == "script" else section
    return "blueprint" if "use_blueprint" in config else "schema"


async def raise_if_core_rejected(
    client: Any,
    exc: HomeAssistantAPIError,
    config: dict[str, Any],
    *,
    context: dict[str, Any],
    bp_warnings: list[str],
    domain: str = "automation",
) -> None:
    """Raise a write's 400 that Core answered as its rejection; return otherwise."""
    core_text = core_rejection_text(exc)
    if core_text is None:
        return
    context = {**context, **core_validation_errors(exc)}
    if (
        exc.key_refused
        if isinstance(exc, ConfigRejected)
        else config_key_malformed(core_text)
    ):
        # Core refused the key before it judged the config: no config hint applies.
        suggestions = [f"Use the {domain} id Core suggests in its message"]
        if bp_warnings:
            suggestions.append(bp_warnings_suggestion(bp_warnings))
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_FAILED,
                f"Home Assistant rejected the {domain}'s id: {core_text}",
                suggestions=suggestions,
                context={**context, "failed_section": "id"},
            )
        )
    await raise_core_rejection(
        client,
        core_text,
        config,
        failed_section=await failed_section_from_core(client, config, domain),
        context=context,
        bp_warnings=bp_warnings,
        domain=domain,
    )


@no_component_only
async def _subscription_first_event(client: Any, command: str) -> dict[str, Any] | None:
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        sub_id, queue = await ws.subscribe_command(command)
    except (HomeAssistantError, OSError, ConnectionClosed) as exc:
        logger.debug("%s failed: %s", command, exc)
        return None
    try:
        message = await asyncio.wait_for(queue.get(), timeout=DESCRIPTIONS_TIMEOUT_S)
    except TimeoutError:
        return None
    finally:
        await ws.release_subscription(sub_id)
    event = message.get("event") if isinstance(message, dict) else None
    return event if isinstance(event, dict) else None


async def platform_descriptions(
    client: Any, kind: Literal["trigger", "condition"]
) -> dict[str, Any] | None:
    """Core's description of every registered trigger or condition, by key."""
    descriptions = await automation_describe(client, kind)
    if descriptions is not None:
        return descriptions
    return await _subscription_first_event(client, f"{kind}_platforms/subscribe")


def closest_matches(key: str, candidates: list[str]) -> list[str]:
    """Registered keys nearest to ``key``.

    Searched within the key's domain when Core registers one: the domain is
    the part a caller has right, and a renamed key's replacement lives there
    (``schedule.turned_on`` is now ``schedule.block_started``, which no
    lookalike from another domain would surface). Across every domain
    otherwise, which also serves a misspelt domain. A key nothing comes close
    to gets no hint: the domain's other keys are not corrections.
    """
    domain, dot, _ = key.partition(".")
    if dot and (same := [c for c in candidates if c.startswith(f"{domain}.")]):
        return difflib.get_close_matches(key, same, n=3, cutoff=0.5)
    return difflib.get_close_matches(key, candidates, n=3, cutoff=0.5)


def _platform_condition(config: dict[str, Any]) -> bool:
    conditions = config.get("conditions", config.get("condition"))
    items = conditions if isinstance(conditions, list) else [conditions]
    return any(
        isinstance(c, dict) and "platform" in c and "condition" not in c for c in items
    )


def _item_wrapped(value: Any) -> bool:
    """A list some MCP clients send as an object (#2548)."""
    return isinstance(value, dict) and list(value) == ["item"]


def text_suggestions(core_text: str, config: dict[str, Any]) -> list[str]:
    """Targeted hints for Core rejections agents commonly cause."""
    suggestions = []
    if variables_not_a_mapping(core_text):
        suggestions.append(
            "variables must be a dict mapping names to values, "
            'e.g. {"variables": {"my_var": 42}}'
        )
    if unexpected_condition_value(core_text) and _platform_condition(config):
        suggestions.append(
            "A condition uses 'platform' (trigger syntax); conditions use "
            "'condition', e.g. {'condition': 'state', ...}."
        )
    key = rejected_key(core_text)
    if key and (config.get(key) == "" or _item_wrapped(config.get(key))):
        suggestions.append(
            f"Check {key}: a list is sent as a JSON array, not as "
            '{"item": ...} or "". If it still arrives that way, pass the whole '
            "config as one JSON-encoded string"
        )
    return suggestions


def _misplaced_key_suggestions(
    core_text: str, errors: list[Any], config: dict[str, Any], domain: str
) -> list[str]:
    """Hints for an automation holding a key of a script or of this tool, once
    Core refused that key."""
    if domain != "automation":
        return []
    refused = {rejected_key(core_text)}
    refused |= {e["path"][0] for e in errors if isinstance(e, dict) and e.get("path")}
    suggestions = []
    if "sequence" in refused and not {"actions", "action"} & config.keys():
        suggestions += [
            "Did you mean ha_config_set_script? Scripts use 'sequence' directly.",
            "For an automation, use 'triggers' and 'actions' instead of 'sequence'.",
        ]
    if "enabled" in refused:
        remove = (
            "Remove 'enabled' from config and pass enabled=True or False to "
            "ha_config_set_automation; enabled=None leaves the current state"
        )
        suggestions += [remove]
    return suggestions


async def raise_core_rejection(
    client: Any,
    core_text: str,
    config: dict[str, Any],
    *,
    failed_section: str | None,
    context: dict[str, Any],
    bp_warnings: list[str],
    domain: str = "automation",
) -> NoReturn:
    """Raise VALIDATION_FAILED with Core's text and the hints it supports."""
    error_context: dict[str, Any] = {**context, "failed_section": failed_section}
    suggestions = text_suggestions(core_text, config)
    suggestions += _misplaced_key_suggestions(
        core_text, context.get("errors", []), config, domain
    )
    # Core's message names its first error only; its list names each.
    texts = [core_text] + [
        e["message"]
        for e in context.get("errors", [])
        if isinstance(e, dict) and isinstance(e.get("message"), str)
    ]
    unknown: dict[tuple[str, str], None] = {}
    for text in texts:
        if match := invalid_platform_key(text):
            unknown[(match.group(1), match.group(2))] = None
    hints: list[str] = []
    for kind_text, key in unknown:
        kind = cast(Literal["trigger", "condition"], kind_text)
        try:
            descriptions = await platform_descriptions(client, kind) or {}
        except ToolError, HomeAssistantError:
            continue  # a hint read that fails keeps Core's rejection as it is
        matches = closest_matches(key, sorted(descriptions))
        if not matches:
            continue
        if "closest_matches" not in error_context:
            description = descriptions.get(matches[0])
            if isinstance(description, dict):
                error_context["platform_description"] = description
        listed = error_context.setdefault("closest_matches", [])
        listed.extend(m for m in matches if m not in listed)
        hints.append(
            f"Home Assistant has no {kind} '{key}'. Registered {kind}s "
            f"closest to it: {', '.join(matches)}."
        )
    suggestions[:0] = hints
    if failed_section == "blueprint":
        suggestions.append(
            f"Use ha_manage_blueprints(action='list', domain='{domain}') to list "
            "available blueprints"
        )
    suggestions.append(f"Use ha_get_skill_guide for {domain} examples")
    if bp_warnings:
        suggestions.append(bp_warnings_suggestion(bp_warnings))
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_FAILED,
            f"Home Assistant rejected the {domain}: {core_text}",
            suggestions=suggestions,
            context=error_context,
        )
    )
