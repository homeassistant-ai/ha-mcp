"""In-memory, per-process approval queue with args-hash binding and remember-cache."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

import anyio

logger = logging.getLogger(__name__)

Decision = Literal["pending", "approved", "denied"]


def compute_args_hash(args: dict[str, Any]) -> str:
    """Canonical sha256 of args. Same hash function used at insert and lookup."""
    payload = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass
class PendingApproval:
    token: str
    tool_name: str
    args_hash: str
    args: dict[str, Any]
    created_at: datetime
    expires_at: datetime
    _decision: Decision = "pending"
    _event: anyio.Event = field(default_factory=anyio.Event)
    _claimed: bool = False
    _notified: bool = False

    @property
    def decision(self) -> Decision:
        return self._decision

    def decide(self, outcome: Literal["approved", "denied"]) -> bool:
        """Transition pending -> outcome exactly once. Returns False if already decided."""
        if self._decision != "pending":
            return False
        self._decision = outcome
        self._event.set()
        return True

    async def wait(self) -> Decision:
        """Block until decided; return the final Decision."""
        await self._event.wait()
        return self._decision

    def claim(self) -> bool:
        """Take exclusive ownership of this approval. False if already taken.

        ``decide()`` wakes every waiter sharing this entry, and each one
        would otherwise consume it and dispatch — one click authorizing N
        executions (issue #2387). This is the same one-shot transition
        ``decide()`` uses, and for the same reason: exactly one caller may
        act on a given decision.

        The flag lives on the entry rather than on queue membership
        because ``_sweep_expired`` can drop an approved row (it ignores
        ``decision``) while a waiter still holds this reference and is
        legitimately entitled to consume it. There is no ``await`` here,
        so the check-and-set cannot interleave with another task.
        """
        if self._claimed:
            return False
        self._claimed = True
        return True

    def mark_notified(self) -> bool:
        """Take ownership of announcing this entry. False if already taken.

        Concurrent identical calls share one entry (``find_or_create``), and
        a caller that joins an existing row must not fire a second Home
        Assistant event for the request the user has already been told
        about. Same one-shot shape as ``claim()``: there is no ``await``
        here, so the check-and-set cannot interleave with another task.
        """
        if self._notified:
            return False
        self._notified = True
        return True

    def __post_init__(self) -> None:
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")


# What a decision did, for a caller that has to report it rather than just
# branch on it. ``approve``/``deny`` keep returning a bool because that is
# all their callers in the settings UI and the developer tool ever needed;
# a decision arriving over the event bus has to say WHY it did not apply,
# and the queue is the only place that knows. The values are part of the
# event payload, so they are a stable vocabulary rather than prose.
class DecisionOutcome(StrEnum):
    APPLIED = "applied"
    EXPIRED = "expired"
    UNKNOWN_TOKEN = "unknown_token"
    ALREADY_DECIDED = "already_decided"


class ApprovalQueue:
    """In-memory per-process approval queue with args-hash binding.

    Pending approvals are bound to (tool_name, sha256(canonical_args)).
    A re-call with mutated args produces a different hash and a new
    pending entry, so an approval cannot be silently repurposed.

    **Single-process only.** Multi-worker deployments (e.g.
    ``uvicorn --workers N``) are unsupported — approvals created on
    worker A do NOT propagate to worker B, so a re-call routed to a
    different worker will look like a brand-new approval request.
    The standard ha-mcp deployments (stdio, addon, ha-mcp-web) all
    run single-worker.

    **Restart loses pending tokens.** The persistent ``tool_policy.json``
    rules survive a restart, but any in-flight approval tokens do not.
    Users will need to re-issue an approval click after a restart.
    """

    # Hard cap on pending entries to prevent memory exhaustion if an LLM
    # in a retry loop with mutated args creates a new entry every call.
    # When the cap is hit, eviction runs in this order:
    #   1. _sweep_expired() — drop TTL-elapsed entries first
    #   2. then evict already-resolved (approved/denied) entries by age
    #   3. only if still over the cap, evict oldest pending entries —
    #      and fire their _event so any waiter wakes up immediately
    #      rather than blocking the full wait_seconds against a row
    #      that no longer exists.
    # 1000 is well above any realistic interactive use; an attacker
    # probing past the cap just churns the queue.
    PENDING_CAP = 1000

    def __init__(self) -> None:
        self._by_token: dict[str, PendingApproval] = {}
        self._remember: dict[tuple[str, str], datetime] = {}
        # Serialises find_or_create against concurrent on_call_tool
        # invocations with identical (tool_name, args_hash) — without it
        # two coroutines could both find() == None then both create()
        # separate pending entries, and approving one would leave the
        # other waiter blocked forever.
        self._create_lock = anyio.Lock()

    # --- remember cache ---
    def remember(self, tool_name: str, args_hash: str, *, minutes: int) -> None:
        if minutes <= 0:
            return
        self._remember[(tool_name, args_hash)] = datetime.now(UTC) + timedelta(
            minutes=minutes
        )

    def is_remembered(self, tool_name: str, args_hash: str) -> bool:
        until = self._remember.get((tool_name, args_hash))
        if until is None:
            return False
        if datetime.now(UTC) >= until:
            self._remember.pop((tool_name, args_hash), None)
            return False
        return True

    def clear_remember_cache(self) -> None:
        """Drop every remembered approval. Called when the policy is
        saved so a tightened rule takes effect immediately instead of
        being silently bypassed by an in-flight remembered approval
        until its window expires."""
        self._remember.clear()

    # --- pending entries lifecycle ---
    def create(
        self,
        tool_name: str,
        args_hash: str,
        args: dict[str, Any],
        *,
        ttl_minutes: int,
    ) -> PendingApproval:
        # Enforce PENDING_CAP. Order matters — see class docstring.
        if len(self._by_token) >= self.PENDING_CAP:
            self._sweep_expired()
            if len(self._by_token) >= self.PENDING_CAP:
                self._evict_to_make_room()
        now = datetime.now(UTC)
        entry = PendingApproval(
            token=secrets.token_urlsafe(24),
            tool_name=tool_name,
            args_hash=args_hash,
            args=args,
            created_at=now,
            expires_at=now + timedelta(minutes=ttl_minutes),
        )
        self._by_token[entry.token] = entry
        return entry

    async def find_or_create(
        self,
        tool_name: str,
        args_hash: str,
        args: dict[str, Any],
        *,
        ttl_minutes: int,
    ) -> PendingApproval:
        """Atomic find-then-create: prevents two concurrent on_call_tool
        coroutines with identical (tool_name, args_hash) from creating
        two separate pending entries that would then each block their
        own waiter independently."""
        async with self._create_lock:
            existing = self.find(tool_name, args_hash)
            if existing is not None:
                return existing
            return self.create(tool_name, args_hash, args, ttl_minutes=ttl_minutes)

    def find(self, tool_name: str, args_hash: str) -> PendingApproval | None:
        self._sweep_expired()
        for entry in self._by_token.values():
            if entry.tool_name == tool_name and entry.args_hash == args_hash:
                return entry
        return None

    def get(self, token: str) -> PendingApproval | None:
        self._sweep_expired()
        return self._by_token.get(token)

    def list_pending(self) -> list[PendingApproval]:
        self._sweep_expired()
        return [e for e in self._by_token.values() if e.decision == "pending"]

    def decide_with_outcome(
        self, token: str, decision: Literal["approve", "deny"]
    ) -> DecisionOutcome:
        """Decide ``token`` and say what happened, not merely whether it worked.

        Same work as ``approve``/``deny`` -- those delegate here -- with the
        distinction the logs already draw kept in the return value: a TTL
        that ran out while a phone notification sat unread is a different
        thing from a token nobody ever issued, and a caller that has to
        tell the user which one it was cannot get that from a bool.
        """
        if self._expire([token], decision):
            return DecisionOutcome.EXPIRED
        return self._decide_swept(token, decision)

    def _decide_swept(
        self, token: str, action: Literal["approve", "deny"]
    ) -> DecisionOutcome:
        """Decide ``token`` after ``_expire`` has swept and reported on it."""
        entry = self._by_token.get(token)
        if entry is None:
            # WARNING because on a security-gating endpoint this means
            # either a UI bug, a stale tab racing the sweeper, or an
            # attacker probing tokens -- operator should see it. An entry
            # that merely ran out of TTL was reported by ``_expire``, at
            # INFO, before this ran, so a late click on a phone notification
            # does not read as a probe.
            logger.warning("approval_queue.%s: unknown token %s", action, token)
            return DecisionOutcome.UNKNOWN_TOKEN
        if entry.decide("approved" if action == "approve" else "denied"):
            return DecisionOutcome.APPLIED
        # INFO -- could be a legitimate race (two approvers, or a quick
        # double-click) rather than a security signal.
        logger.info(
            "approval_queue.%s: token %s already decided as %s",
            action,
            token,
            entry.decision,
        )
        return DecisionOutcome.ALREADY_DECIDED

    def decide_many(
        self, tokens: Iterable[str], decision: Literal["approve", "deny"]
    ) -> dict[str, DecisionOutcome]:
        """Decide each listed token once and say what happened to each.

        Only the listed tokens: the caller names what it showed the user.
        One sweep covers the whole list: a sweep per token would remove an
        expired neighbour before its own turn and report it as unknown.
        Nothing awaits between the sweep and the decisions, so no other task
        can remove a listed token in between and turn it into an unknown one.
        """
        listed = list(dict.fromkeys(tokens))
        expired = self._expire(listed, decision)
        return {
            token: DecisionOutcome.EXPIRED
            if token in expired
            else self._decide_swept(token, decision)
            for token in listed
        }

    def approve(self, token: str) -> bool:
        """Mark the entry approved. False if unknown, expired or already decided.

        The sweep is what makes the TTL binding for every decider, not only
        for the ones that happen to read the queue first. The settings UI's
        single-card route calls ``get`` before approving and so expires the
        entry on the way in; a decision arriving on the event bus does not,
        and without this an entry whose TTL elapsed while its caller was
        retrying could still be approved -- waking a retry that is holding
        the same row and dispatching the tool long after the window closed.
        """
        return self.decide_with_outcome(token, "approve") is DecisionOutcome.APPLIED

    def deny(self, token: str) -> bool:
        """Mark the entry denied. False if unknown, expired or already decided.

        Expires first, for the reason ``approve`` gives: the TTL has to mean
        the same thing to a decision from the bus as to one from the tab.
        """
        return self.decide_with_outcome(token, "deny") is DecisionOutcome.APPLIED

    def _expire(self, tokens: Iterable[str], action: str) -> set[str]:
        """Sweep, and report which of ``tokens`` are gone because their TTL ran out.

        The sweep is what makes the TTL binding for a decision, and the
        return value is what keeps an ordinary expiry distinguishable from
        an unknown token: both leave the queue without the entry, but only
        one of them is worth an operator's attention.
        """
        known_before = [token for token in tokens if token in self._by_token]
        self._sweep_expired()
        expired = {token for token in known_before if token not in self._by_token}
        for token in expired:
            logger.info(
                "approval_queue.%s: token %s expired before the decision reached it",
                action,
                token,
            )
        return expired

    def remove(self, token: str) -> None:
        self._by_token.pop(token, None)

    def consume_and_maybe_remember(
        self, entry: PendingApproval, *, remember_minutes: int
    ) -> bool:
        """Consume one approval. False when another waiter already did.

        A losing caller must not dispatch on this entry, and must not
        arm the remember-cache from a decision it did not consume.
        """
        if not entry.claim():
            return False
        self.remove(entry.token)
        if remember_minutes > 0:
            self.remember(entry.tool_name, entry.args_hash, minutes=remember_minutes)
        return True

    def _sweep_expired(self) -> None:
        now = datetime.now(UTC)
        stale = [t for t, e in self._by_token.items() if e.expires_at <= now]
        for t in stale:
            self._by_token.pop(t, None)

    def _evict_to_make_room(self) -> None:
        """Evict one entry to bring us back under PENDING_CAP.

        Resolved entries (approved/denied) go first — they're already
        decided and only sitting in the queue because the UI hasn't
        picked them up yet. If none exist, fall back to the oldest
        pending entry AND fire its event so any waiter in
        _wait_for_decision wakes up immediately and observes the
        eviction instead of blocking the full wait_seconds against a
        row that no longer exists.
        """
        overflow = len(self._by_token) - self.PENDING_CAP + 1
        # Sort by (still-pending? then by age) so resolved entries are
        # at the front of the evict list.
        ordered = sorted(
            self._by_token.values(),
            key=lambda e: (e.decision == "pending", e.created_at),
        )
        for stale in ordered[:overflow]:
            if stale.decision == "pending":
                logger.warning(
                    "approval_queue: PENDING_CAP hit — evicting pending token %s "
                    "(no resolved entries to drop); waiter will be notified",
                    stale.token,
                )
                # Best-effort wake — _event.set() is idempotent and safe
                # on any state. Without this the waiter blocks until its
                # wait_seconds deadline.
                stale._event.set()
            self._by_token.pop(stale.token, None)
