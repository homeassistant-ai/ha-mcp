"""What a policy rule can judge of an ``ha_call_assist`` call.

A target is whatever Assist matches: a friendly name, an area, a floor or no
target at all reaches entities the arguments do not name. As with
``ha_call_service``, a condition on the entity then holds in a require-approval
list and never in an allow list. So does one on the domain of a call that gives
none, unless its entity ID says it. The other fields are judged as sent, after
Core has said which of them it takes as given (``as_given``).

With ``llm_api`` the call runs any tool of an LLM API, whose arguments say
nothing certain about what it acts on: an entity condition holds for each of
them. A gate on ``FORMER_LLM_TOOL`` still holds these calls, and an approval of
device control does not extend to them (``covers_llm_calls``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..tools.smart_search.graph import is_entity_id_shaped
from .model import Rule
from .service_calls import UNSEEN

if TYPE_CHECKING:
    from ..client.rest_client import HomeAssistantClient

ASSIST_TOOL = "ha_call_assist"
# The tool that called the LLM APIs' tools before ha_call_assist did, with the
# tool's name as its ``command``.
FORMER_LLM_TOOL = "ha_manage_pipeline"
# What the view adds to the arguments the tool takes.
VIEWED_ARGUMENT = "entity_id"


def is_llm_call(name: str, args: dict[str, Any]) -> bool:
    """Whether the call goes to an LLM API instead of Assist's device control."""
    return name == ASSIST_TOOL and args.get("llm_api") is not None


def as_former_call(args: dict[str, Any]) -> dict[str, Any]:
    """An LLM API call as ``FORMER_LLM_TOOL`` took it, which had no ``wait``."""
    rest = {k: v for k, v in args.items() if k != "tool" and k != "wait"}
    return {**rest, "command": args["tool"]} if "tool" in args else rest


def covers_llm_calls(rule: Rule) -> bool:
    """Whether an allow rule may approve an LLM API call: one on ha_call_assist
    has to read ``llm_api``, or it was written for device control only. A rule
    on the whole of ``args`` reads it when it gives the arguments to equal."""
    if rule.tool_name != ASSIST_TOOL:
        return True
    return any(
        (path := predicate.path.removeprefix("args.")) == "llm_api"
        or (path == "args" and predicate.op in ("eq", "in"))
        for predicate in rule.when
    )


def _named_entity(args: dict[str, Any]) -> str | None:
    """The entity ID the call targets, if it names one. The component matches a
    name of that form to that entity only (``assist_control.py``), so a friendly
    name such as "node.js" cannot pass for one. An LLM API tool's may mean
    anything."""
    if is_llm_call(ASSIST_TOOL, args):
        return None
    data = args.get("data")
    name = data.get("name") if isinstance(data, dict) else None
    return name if isinstance(name, str) and is_entity_id_shaped(name) else None


def reaches_unseen(args: dict[str, Any]) -> bool:
    """Whether Assist's matching decides which entities the call acts on. Never
    for an LLM API call: what such a tool acts on is not read from its
    arguments, so its approval is for that tool with those arguments, as it
    was on ``FORMER_LLM_TOOL``."""
    if is_llm_call(ASSIST_TOOL, args):
        return False
    return bool(args.get("tool")) and _named_entity(args) is None


def assist_call_view(args: dict[str, Any]) -> dict[str, Any]:
    """``args`` with the entity they target under ``entity_id`` too, where a
    rule for every tool reads it, or a stand-in there and in ``data.name`` for
    the entities only Assist knows."""
    describes = is_llm_call(ASSIST_TOOL, args) and args.get("data") is None
    if describes or not args.get("tool"):
        return args
    entity_id = _named_entity(args)
    named = entity_id or UNSEEN
    data = args.get("data") or {}
    if not isinstance(data, dict):
        return {**args, VIEWED_ARGUMENT: named, "data": UNSEEN}
    domain = data.get("domain") or (
        entity_id.partition(".")[0] if entity_id else UNSEEN
    )
    return {
        **args,
        VIEWED_ARGUMENT: named,
        "data": {**data, "domain": domain, "name": named},
    }


class _Given(dict[str, Any]):
    """The fields Core takes as given, of the ``sent`` ones."""

    def __init__(self, given: dict[str, Any], sent: dict[str, Any]) -> None:
        super().__init__(given)
        self.sent = sent


async def as_given(client: HomeAssistantClient, args: dict[str, Any]) -> dict[str, Any]:
    """``args`` without the fields Core takes as not given, such as a blank area,
    which would act on more than the call says. Raises as the tool itself does
    where the component cannot be asked."""
    # Imported here: the tool's module needs the policy package through its base.
    from ..tools.tools_call_assist import ask_component

    data = args.get("data")
    if not isinstance(data, dict) or not data or is_llm_call(ASSIST_TOOL, args):
        return args
    given = (await ask_component(client, read=data))["given"]
    return {**args, "data": _Given(given, data)}


def as_sent(args: dict[str, Any]) -> dict[str, Any]:
    """The arguments of the call itself, before ``as_given``."""
    data = args.get("data")
    return {**args, "data": data.sent} if isinstance(data, _Given) else args
