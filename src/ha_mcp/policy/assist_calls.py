"""What a policy rule can judge of an ``ha_call_assist`` call.

A target is whatever Assist matches: a friendly name, an area, a floor or no
target at all reaches entities the arguments do not name. As with
``ha_call_service``, a condition on the entity then holds in a require-approval
list and never in an allow list. So does one on the domain of a call that gives
none, unless its entity ID says it. The other fields are judged as sent, after
Core has said which of them it takes as given (``as_given``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..tools.smart_search.graph import is_entity_id_shaped
from .service_calls import UNSEEN

if TYPE_CHECKING:
    from ..client.rest_client import HomeAssistantClient

ASSIST_TOOL = "ha_call_assist"
# What the view adds to the arguments the tool takes.
VIEWED_ARGUMENT = "entity_id"


def _named_entity(args: dict[str, Any]) -> str | None:
    """The entity ID the call targets, if it names one. The component matches a
    name of that form to that entity only (``assist_control.py``), so a friendly
    name such as "node.js" cannot pass for one."""
    data = args.get("data")
    name = data.get("name") if isinstance(data, dict) else None
    return name if isinstance(name, str) and is_entity_id_shaped(name) else None


def reaches_unseen(args: dict[str, Any]) -> bool:
    """Whether the call acts on entities it does not name by ID."""
    return bool(args.get("tool")) and _named_entity(args) is None


def assist_call_view(args: dict[str, Any]) -> dict[str, Any]:
    """``args`` with the entity they target under ``entity_id`` too, where a
    rule for every tool reads it, or a stand-in there and in ``data.name`` for
    the entities only Assist knows."""
    if not args.get("tool"):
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
    if not isinstance(data, dict) or not data:
        return args
    given = (await ask_component(client, read=data))["given"]
    return {**args, "data": _Given(given, data)}


def as_sent(args: dict[str, Any]) -> dict[str, Any]:
    """The arguments of the call itself, before ``as_given``."""
    data = args.get("data")
    return {**args, "data": data.sent} if isinstance(data, _Given) else args
