"""Ask the user, through MRTR elicitation, to decide a held tool call.

A result carrying only ``requestState`` gives the client nothing to show its
user, and the spec lets a client stop there instead of retrying. The only
in-band way to reach the user is an ``inputRequests`` entry, and a server may
send one only for a capability the client declared. So a client that declares
form elicitation is told, after a short first wait, to decide the call in the
ha-mcp settings; every other client keeps the blocking wait and its
approval-required error.

FastMCP seals requestState and binds it to the wire call and principal. This
module additionally binds the resolved leaf tool, policy and queue entry. The
state is a reference to a decision, never an approval supplied by the client:
the elicitation answer can stop or deny a call, never approve it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from time import time
from typing import Literal, NoReturn, cast, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ha_mcp._vendor.fastmcp.server.middleware.middleware import MiddlewareContext
from ha_mcp._vendor.fastmcp.tools.base import InputRequiredToolResult
from ha_mcp._vendor.mcp_types import (
    ElicitRequest,
    ElicitRequestFormParams,
    InputRequiredResult,
)
from ha_mcp._vendor.mcp_types.version import MODERN_PROTOCOL_VERSIONS

from ..errors import ErrorCode, create_error_response
from ..mcp_client_context import (
    client_capabilities,
    declares_form_elicitation,
    protocol_version,
)
from ..renamed_tools import current_tool_name
from ..tool_dispatch import CALL_PROXY_META_TOOLS
from ..tools.helpers import raise_tool_error
from .approval_queue import ApprovalQueue, PendingApproval, compute_args_hash
from .model import Policy

logger = logging.getLogger(__name__)

# Leave room below the SDK's default ten-round limit for a normal final error.
MAX_CONTINUATIONS = 8
# How long a call waits before asking; a quick approval never prompts.
ROUND_WAIT_SECONDS = 10
APPROVAL_INPUT_KEY = "ha_mcp_approval"

ApprovalAnswer = Literal["accept", "decline", "cancel"]


def supports_mrtr(context: MiddlewareContext) -> bool:
    """Use MRTR only where the client can show the ask and a retry resumes this dispatch."""
    ctx = context.fastmcp_context
    if protocol_version(ctx) not in MODERN_PROTOCOL_VERSIONS:
        return False
    if not declares_form_elicitation(client_capabilities(ctx)):
        return False
    request = getattr(ctx, "request_context", None)
    params = getattr(getattr(request, "_srctx", None), "params", None)
    if not isinstance(params, Mapping):
        return False
    from ..instance_identifier import canonical_tool_name

    name = current_tool_name(canonical_tool_name(str(params.get("name", ""))))
    if name in CALL_PROXY_META_TOOLS:
        args = params.get("arguments") or {}
        if isinstance(args, dict):
            name = current_tool_name(canonical_tool_name(str(args.get("name", ""))))
    # Nested code-mode calls keep blocking approval: replaying their outer
    # script could repeat effects that ran before it reached the gated tool.
    return name == current_tool_name(canonical_tool_name(context.message.name))


def approval_answer(context: MiddlewareContext) -> ApprovalAnswer | None:
    """The user's answer to the approval elicitation, if this retry carries one."""
    responses = getattr(context.fastmcp_context, "input_responses", None)
    if not responses:
        return None
    answer = responses.get(APPROVAL_INPUT_KEY)
    action = getattr(answer, "action", None)
    if action not in get_args(ApprovalAnswer):
        logger.warning(
            "approval elicitation: unreadable answer (keys %s, value %r); asking again",
            sorted(responses),
            answer,
        )
        return None
    return cast("ApprovalAnswer", action)


def _approval_request(tool_name: str, wait_seconds: int) -> ElicitRequest:
    return ElicitRequest(
        params=ElicitRequestFormParams(
            # Clients may render this on one truncated line: keep it short.
            message=(
                f"Approve {tool_name} in ha-mcp > Tool Security Policies and "
                f"Accept here (either order, within {wait_seconds} s of the call)."
            ),
            # A bool field rather than an empty schema: FastMCP notes some
            # clients render an empty schema as a blank, non-functional form.
            requested_schema={
                "type": "object",
                "properties": {
                    "decided": {
                        "type": "boolean",
                        "title": "Continue once approved in the ha-mcp settings",
                        "default": True,
                    }
                },
                "required": ["decided"],
            },
        )
    )


def _policy_hash(policy: Policy) -> str:
    return compute_args_hash(
        {
            "rule_effect": policy.rule_effect,
            "rules": [r.model_dump() for r in policy.rules],
        }
    )


def _cannot_resume() -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.USER_APPROVAL_REQUIRED,
            "This approval continuation is no longer valid. No tool was executed "
            "by this retry. Check the original call's outcome before issuing a "
            "fresh call; it may already have used the approval.",
            suggestions=[
                (
                    "Check the target's current state; the user can check the "
                    "Tool Security Policies tab."
                ),
                "A fresh call may require a new approval.",
            ],
        )
    )


def _window_ended() -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.USER_APPROVAL_REQUIRED,
            "The approval window for this call has ended. This retry executed "
            "nothing, but an earlier attempt of this call may already have run: "
            "check its outcome before calling the tool again.",
            suggestions=[
                "Check the target's current state before re-calling.",
                "A fresh call may need a new approval on the Tool Security Policies tab.",
            ],
        )
    )


class ApprovalContinuation(BaseModel):
    """Small, sealed reference retaining one logical call's deadline and window."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    kind: Literal["ha_mcp_approval"] = "ha_mcp_approval"
    token: str
    tool_name: str
    args_hash: str
    policy_hash: str
    deadline: float
    window_seconds: int
    rounds: int = Field(default=0, ge=0, le=MAX_CONTINUATIONS)

    @classmethod
    def resume(
        cls,
        context: MiddlewareContext,
        queue: ApprovalQueue,
        name: str,
        args_hash: str,
        policy: Policy,
    ) -> tuple[ApprovalContinuation, PendingApproval] | None:
        """Resolve only the original live entry, including on concurrent retries."""
        ctx = context.fastmcp_context
        if ctx is None or not supports_mrtr(context):
            return None
        state = ctx.request_state
        if state is None:
            return None
        try:
            continuation = cls.model_validate_json(state)
        except ValidationError:
            _cannot_resume()
        pending = queue.get(continuation.token)
        # A late answer is ordinary user latency, not a stale or reused
        # state: past the deadline the gate waits no longer and ends with
        # the normal approval outcome, so the deadline is not checked here.
        if pending is None and continuation.deadline <= time():
            _window_ended()
        if (
            pending is None
            or continuation.tool_name != name
            or continuation.args_hash != args_hash
            or pending.tool_name != name
            or pending.args_hash != args_hash
            or continuation.policy_hash != _policy_hash(policy)
        ):
            _cannot_resume()
        return continuation, pending

    @classmethod
    def open_entry(
        cls, context: MiddlewareContext, queue: ApprovalQueue, name: str
    ) -> PendingApproval | None:
        """The entry this retry of ``name`` resumes, None when it resumes none.

        Refuses a retry whose entry is gone: it may have been denied, or its
        approval used.
        """
        state = getattr(context.fastmcp_context, "request_state", None)
        if state is None:
            return None
        try:
            continuation = cls.model_validate_json(state)
        except ValidationError:
            return None
        if continuation.tool_name != name:
            return None
        pending = queue.get(continuation.token)
        if pending is None:
            _cannot_resume()
        return pending

    @classmethod
    def start(
        cls,
        pending: PendingApproval,
        policy: Policy,
        wait_seconds: int,
        *,
        dynamic_targets: bool,
    ) -> ApprovalContinuation:
        deadline = min(time() + wait_seconds, pending.expires_at.timestamp())
        if dynamic_targets:
            # A client that never resumes must not leave an approvable dynamic
            # entry behind after its original invocation's wait window.
            pending.expires_at = datetime.fromtimestamp(deadline, UTC)
        return cls(
            token=pending.token,
            tool_name=pending.tool_name,
            args_hash=pending.args_hash,
            policy_hash=_policy_hash(policy),
            deadline=deadline,
            window_seconds=wait_seconds,
        )

    def wait_seconds(self, *, confirmed: bool) -> float:
        """Wait briefly before asking; once the user confirmed, use the whole window."""
        remaining = self.deadline - time()
        if confirmed:
            return max(0, remaining)
        return max(0, min(ROUND_WAIT_SECONDS, remaining))

    def next_result(self, queue: ApprovalQueue) -> InputRequiredToolResult | None:
        """Ask the user to decide, without granting, consuming or extending approval."""
        if (
            self.rounds >= MAX_CONTINUATIONS
            or time() >= self.deadline
            or queue.get(self.token) is None
        ):
            return None
        state = self.model_copy(update={"rounds": self.rounds + 1})
        return InputRequiredToolResult(
            InputRequiredResult(
                input_requests={
                    APPROVAL_INPUT_KEY: _approval_request(
                        self.tool_name, self.window_seconds
                    )
                },
                request_state=state.model_dump_json(),
            )
        )
