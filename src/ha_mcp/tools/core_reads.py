"""Answers of Core's own Home Assistant LLM API tools, asked for together.

The ``ha_mcp_tools`` component runs them in process (``core_reads.py`` there).
A tool this Home Assistant does not have, or that refuses, takes nothing from
the other answers.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from .component_advice import component_unusable_warning
from .component_api import ask_component, get_component_caps


class CoreCall(NamedTuple):
    """One of Core's tools and its arguments."""

    tool: str
    args: dict[str, Any]


class CoreAnswer(NamedTuple):
    """Core's data, whole, or why there is none. ``unavailable``: the tool
    could not be asked (no component, an older Core, an integration not
    loaded); otherwise the problem is Core's own refusal."""

    data: dict[str, Any] | None
    problem: str = ""
    unavailable: bool = False


def core_answer(tool: str, reply: dict[str, Any]) -> CoreAnswer:
    """The component's reply to one call."""
    if "answer" in reply:
        return CoreAnswer(reply["answer"])
    if missing := reply.get("missing"):
        if missing["loaded"]:
            # Only for 2026.12: remove once 2027.1 is released.
            needs = f"{tool} needs Home Assistant 2027.1 or newer"
            return CoreAnswer(None, needs, unavailable=True)
        integration = missing["integration"]
        not_loaded = f"The {integration} integration is not loaded"
        return CoreAnswer(None, not_loaded, unavailable=True)
    error = reply["error"]
    return CoreAnswer(None, str(error.get("error_text") or error.get("error")))


async def ask_core_tools(
    client: Any, calls: dict[str, CoreCall]
) -> dict[str, CoreAnswer]:
    """The :class:`CoreAnswer` to each call, by the key it is given under."""
    if not calls:
        return {}
    reply = await ask_component(
        client, "core_tools", calls=[call._asdict() for call in calls.values()]
    )
    if reply is None:
        caps = await get_component_caps(client)
        without = f"{', '.join(calls)} could not be read"
        problem = component_unusable_warning(caps, without)
        return dict.fromkeys(calls, CoreAnswer(None, problem, unavailable=True))
    return {
        key: core_answer(call.tool, answer)
        for (key, call), answer in zip(calls.items(), reply["answers"], strict=True)
    }
