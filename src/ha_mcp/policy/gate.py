"""Build the gate every tool call goes through, for one server."""

from functools import partial
from typing import TYPE_CHECKING, NamedTuple

from ..policy_status import policies_enabled
from ..utils.data_paths import get_data_dir
from .approval_queue import ApprovalQueue
from .decisions import ApprovalResponseListener
from .middleware import PolicyMiddleware
from .model import Policy
from .persistence import load_policy
from .server_channels import approval_ws_client, emit_approval_result_as

if TYPE_CHECKING:
    from ..server import HomeAssistantSmartMCPServer


class PolicyGate(NamedTuple):
    """The gate and what the server's other parts share with it."""

    middleware: PolicyMiddleware
    queue: ApprovalQueue
    listener: ApprovalResponseListener


def build_policy_gate(server: HomeAssistantSmartMCPServer) -> PolicyGate:
    """The gate for ``server``, which asks for the switch on every call.

    Nothing here is guarded: a server without its gate would run every call, so
    it must not start.
    """
    data_dir = get_data_dir()
    queue = ApprovalQueue()

    def policy_provider() -> Policy:
        # Re-read from disk each call so UI edits via PUT /api/policy/config
        # take effect immediately. The file is tiny; the cost is negligible
        # relative to the network/HA roundtrip of a gated tool call.
        return load_policy(data_dir)

    # Reads the same policy file as the middleware, so the toggle that opens
    # this channel is the one the user flips in the settings UI, with no
    # restart in between.
    listener = ApprovalResponseListener(
        policy_provider=policy_provider,
        queue=queue,
        data_dir=data_dir,
        get_ws_client=partial(approval_ws_client, server),
        emit_result=partial(emit_approval_result_as, server),
    )
    middleware = PolicyMiddleware(
        policy_provider=policy_provider,
        queue=queue,
        is_enabled=policies_enabled,
        get_client=lambda: server.client,
        ensure_decisions_listener=listener.ensure_subscribed,
    )
    return PolicyGate(middleware, queue, listener)
