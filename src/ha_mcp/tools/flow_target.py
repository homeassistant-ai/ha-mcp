"""What a flow step call drives (``FlowTarget``) and what it got back
(``FlowOutcome``), shared by the component route (``integration_flow_steps``)
and the route for installs without the component (``flow_steps_rest``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

FlowKind = Literal["config", "options", "reconfigure", "reauth", "subentry", "repair"]

# Core's step types after which its flow manager no longer holds the flow.
_ENDED_STEP_TYPES = ("create_entry", "abort")


@dataclass(frozen=True)
class FlowTarget:
    """The flow a call drives. ``domain`` is the integration for a config
    flow, the entry's domain for the entry's flows and the issue's domain for
    a Repairs fix flow. A subentry flow reconfigures ``subentry_id`` when one
    is given and creates a subentry otherwise. ``title`` is the entry's title,
    for a finished options flow's response."""

    kind: FlowKind
    domain: str | None = None
    entry_id: str | None = None
    subentry_type: str | None = None
    subentry_id: str | None = None
    issue_id: str | None = None
    title: str | None = None

    @property
    def edits_existing(self) -> bool:
        """Whether the flow edits something that exists, so an answer goes
        over the values its form shows, as the Home Assistant dialog posts it."""
        return self.kind != "config" and (
            self.kind != "subentry" or self.subentry_id is not None
        )


@dataclass
class FlowOutcome:
    """Where a flow stands after a call: Core's ``step``, and ``flow_id``
    while the flow is open. Once a flow of an existing entry has ended,
    ``entry_state`` is the entry's state after the reload Core ran and
    ``entry_updated`` whether the flow changed it. ``new_flows`` are Core's
    records of the flows Core opened during the call beside this one (the
    flow a result's ``next_flow`` names)."""

    flow_id: str | None
    step: dict[str, Any]
    unsent: int = 0
    entry_id: str | None = None
    subentry_id: str | None = None
    entry_state: str | None = None
    entry_reason: str | None = None  # Core's reason for a state not loaded.
    entry_updated: bool | None = None
    warnings: list[str] = field(default_factory=list)
    new_flows: list[dict[str, Any]] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.flow_id is not None


def flow_ended(step: dict[str, Any]) -> bool:
    return step.get("type") in _ENDED_STEP_TYPES


def ends_in_error(target: FlowTarget, outcome: FlowOutcome) -> bool:
    """Whether the outcome is an abort that failed the call. A reconfigure,
    reauth or subentry reconfigure flow ends in an abort when it succeeds
    too, and a fix flow that hands over to another flow aborts, so those are
    the caller's to read. The hand-over is Core's raw ``next_flow`` on the
    REST route and the flow Core opened (``new_flows``) on the component's,
    whose formatter drops ``next_flow``."""
    step = outcome.step
    if step.get("type") != "abort" or target.kind in ("reconfigure", "reauth"):
        return False
    if target.kind == "subentry":
        return target.subentry_id is None
    handed_over = bool(step.get("next_flow") or outcome.new_flows)
    return not (target.kind == "repair" and handed_over)


def record_matches(target: FlowTarget, record: dict[str, Any] | None) -> bool:
    """Whether Core's record of a flow (``manager``, ``handler``, ``source``,
    ``entry_id``, ``subentry_id``, ``issue_id``) is the target's flow. Core's
    ``SOURCE_REAUTH`` and ``SOURCE_RECONFIGURE`` are the kinds' names."""
    if not record:
        return False
    manager, handler = record.get("manager"), record.get("handler")
    source = record.get("source")
    if target.kind == "config":
        return (
            manager == "config"
            and handler == target.domain
            and (source not in ("reauth", "reconfigure"))
        )
    if target.kind in ("reconfigure", "reauth"):
        return (
            manager == "config"
            and source == target.kind
            and record.get("entry_id") == target.entry_id
        )
    if target.kind == "options":
        return manager == "options" and handler == target.entry_id
    if target.kind == "subentry":
        return (
            manager == "subentries"
            and handler == [target.entry_id, target.subentry_type]
            and record.get("subentry_id") == target.subentry_id
        )
    return (
        manager == "repairs"
        and handler == target.domain
        and record.get("issue_id") == target.issue_id
    )


class FlowRoute(Protocol):
    """One way of reaching Core's flow managers. Every method raises with
    Core's refusal; ``inspect`` and ``check`` also refuse a flow that is not
    the target's."""

    warnings: list[str]

    async def start(self) -> FlowOutcome:
        """Open the target's flow and return its first step."""

    async def inspect(self, flow_id: str) -> FlowOutcome:
        """The step the flow is at, without answering it."""

    async def answer(
        self,
        flow_id: str,
        *,
        user_input: dict[str, Any] | None = None,
        next_step_id: str | None = None,
    ) -> FlowOutcome:
        """Send one answer or menu choice and return what Core answered."""

    async def check(self, flow_id: str) -> None:
        """Refuse a flow that is not the target's."""

    async def abort(self, flow_id: str) -> None:
        """End the flow."""
