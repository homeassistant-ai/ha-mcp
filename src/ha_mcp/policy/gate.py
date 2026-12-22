"""Build the gate every tool call goes through, for one server."""

import logging
from functools import partial
from typing import TYPE_CHECKING, NamedTuple

from ..policy_status import policies_enabled
from ..utils.data_paths import get_data_dir
from .approval_queue import ApprovalQueue
from .failsafe import FailsafeNoticeMiddleware, FailsafeRules
from .middleware import PolicyMiddleware, Rules
from .model import Policy
from .persistence import load_policy

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..server import HomeAssistantSmartMCPServer
    from .decisions import ApprovalResponseListener

logger = logging.getLogger(__name__)


class PolicyGate(NamedTuple):
    """The gate and what the server's other parts share with it."""

    middleware: PolicyMiddleware
    queue: ApprovalQueue
    # None when deciding approvals from Home Assistant events failed to load.
    listener: ApprovalResponseListener | None
    # Set in failsafe mode only: the rules failed to load.
    failsafe_notice: FailsafeNoticeMiddleware | None


def build_policy_gate(server: HomeAssistantSmartMCPServer) -> PolicyGate:
    """The gate for ``server``, which asks for the switch on every call.

    The queue and the gate itself are not guarded: a server without them would
    run every call, so it must not start. Should the rules fail to load, the
    gate holds every call for approval instead.
    """
    data_dir = get_data_dir()
    queue = ApprovalQueue()

    def policy_provider() -> Policy:
        # Re-read from disk each call so UI edits via PUT /api/policy/config
        # take effect immediately. The file is tiny; the cost is negligible
        # relative to the network/HA roundtrip of a gated tool call.
        return load_policy(data_dir)

    rules, failsafe_notice = _load_rules()
    listener = _load_listener(server, policy_provider, queue)
    return PolicyGate(
        PolicyMiddleware(
            policy_provider=policy_provider,
            queue=queue,
            rules=rules,
            is_enabled=policies_enabled,
            get_client=lambda: server.client,
            ensure_decisions_listener=listener.ensure_subscribed if listener else None,
        ),
        queue,
        listener,
        failsafe_notice,
    )


def _load_rules() -> tuple[Rules, FailsafeNoticeMiddleware | None]:
    try:
        from . import evaluator
    except Exception:
        logger.exception(
            "Tool Security Policies failed to load. While the feature is on, "
            "HA-MCP is in FAILSAFE MODE: the stored rules are not used, and every "
            "tool call except tool search and managing approvals needs approval."
        )
        return FailsafeRules(), FailsafeNoticeMiddleware(policies_enabled)
    return evaluator, None


def _load_listener(
    server: HomeAssistantSmartMCPServer,
    policy_provider: Callable[[], Policy],
    queue: ApprovalQueue,
) -> ApprovalResponseListener | None:
    try:
        from .decisions import ApprovalResponseListener
        from .server_channels import approval_ws_client, emit_approval_result_as

        # Reads the same policy file as the middleware, so the toggle that opens
        # this channel is the one the user flips in the settings UI, with no
        # restart in between.
        return ApprovalResponseListener(
            policy_provider=policy_provider,
            queue=queue,
            data_dir=get_data_dir(),
            get_ws_client=partial(approval_ws_client, server),
            emit_result=partial(emit_approval_result_as, server),
        )
    except Exception:
        logger.exception(
            "Approving tool calls from Home Assistant events failed to load. The "
            "tool security rules still apply; approve in the HA-MCP settings UI."
        )
        return None
