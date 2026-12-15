"""What a call of the developer tool may not send, or lacks."""

from typing import Any

from ..config import Settings
from ..errors import ErrorCode, create_error_response
from ..settings_ui._tools_meta import BPS_MANDATORY_TOOLS, effective_mandatory_tools
from .helpers import raise_tool_error

# What set_tool can change on a tool; a call names at least one.
SET_TOOL_CHANGES = ("state", "llm_api", "gated")


def refuse_unusable_input(
    action: str,
    given: dict[str, Any],
    required: tuple[str, ...],
    optional: tuple[str, ...],
) -> None:
    """Refuse, all at once and before anything runs, missing parameters and
    ones ``action`` would ignore: an ignored one lets a call report success
    for a change it did not make. Names only, since a value can be a secret."""

    def absent(n: str) -> bool:
        # Some clients send "" for what they leave out; only a setting's value
        # can really be an empty text.
        return given[n] is None or (given[n] == "" and n != "value")

    missing = [n for n in required if absent(n)]
    foreign = [n for n in given if n not in (*required, *optional) and not absent(n)]
    problems = [f"{n!r} is required" for n in missing]
    if action == "set_tool" and all(absent(n) for n in SET_TOOL_CHANGES):
        problems.append(f"at least one of {' / '.join(SET_TOOL_CHANGES)} is required")
    problems += [f"{n!r} does not apply" for n in foreign]
    if not problems:
        return
    code = ErrorCode.VALIDATION_MISSING_PARAMETER
    suggestions: list[str] | None = None
    if foreign:
        code = ErrorCode.VALIDATION_INVALID_PARAMETER
        suggestions = [
            f"Leave out {', '.join(foreign)}, or use the action that takes it"
        ]
    raise_tool_error(
        create_error_response(
            code,
            f"action={action!r}: {'; '.join(problems)}. Nothing was done.",
            context={"action": action},
            suggestions=suggestions,
        )
    )


def validate_state_change(
    tool: str, state: str, settings: Settings, env_pinned: dict[str, str]
) -> bool:
    """Validate a state change; return whether it should be persisted.

    Rejects env-pinned flips and disabling a mandatory
    tool (base MANDATORY_TOOLS always, plus the BPS-locked set while
    strict best-practices mode is on) — the web Tools tab locks those
    rows, so the headless path must refuse rather than persist a disable
    that apply_tool_visibility silently reverts at startup. Env-pinned
    no-op re-sends return False (nothing to persist); anything else that
    passes returns True.
    """
    if tool in env_pinned:
        if env_pinned[tool] != state:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"{tool!r} is pinned by DISABLED_TOOLS / PINNED_TOOLS "
                    f"to {env_pinned[tool]!r}; unset the env var to change it.",
                )
            )
        return False
    if state == "disabled" and tool in effective_mandatory_tools(settings):
        if tool in BPS_MANDATORY_TOOLS:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"Refusing to disable {tool!r} while strict "
                    "best-practices mode (enable_strict_mandatory_bps) is on.",
                    suggestions=[
                        "Turn off strict best-practices mode first, then retry."
                    ],
                )
            )
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"{tool!r} is a mandatory tool and is always kept enabled; "
                "it cannot be disabled.",
            )
        )
    return True
