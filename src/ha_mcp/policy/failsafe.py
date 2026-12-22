"""How the server behaves when the tool security policies fail to load."""

import json
from collections.abc import Callable
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.server.middleware.middleware import (
    CallNext,
    Middleware,
    MiddlewareContext,
)
from ha_mcp._vendor.fastmcp.tools.base import InputRequiredToolResult
from ha_mcp._vendor.mcp_types import ElicitRequestFormParams

from ..utils.result_warnings import add_result_warning, with_warning
from .model import Verdict
from .mrtr import APPROVAL_INPUT_KEY

FAILSAFE_WARNING = (
    "Tool Security Policies failed to load when HA-MCP started, so HA-MCP is in "
    "failsafe mode: the user's own rules are not used, and every tool call except "
    "tool search and managing approvals needs the user's approval in the HA-MCP "
    "settings UI. Tell the user. The HA-MCP log has the error."
)


class FailsafeRules:
    """Stands in for ``evaluator``: every call needs an approval of its own."""

    def normalize_stringified_containers(self, value: Any) -> Any:
        return value

    def evaluate(self, *_call: Any) -> Verdict:
        return Verdict.REQUIRE_APPROVAL

    def find_matching_rule(self, *_call: Any) -> None:
        return None

    def has_dynamic_selector_targets(self, *_call: Any) -> bool:
        return True  # unknown here, so no approval is shared or reused

    def has_unresolved_scene_members(self, *_call: Any) -> bool:
        return True


class FailsafeNoticeMiddleware(Middleware):
    """Say in every tool response, and on the approval form, that HA-MCP is in
    failsafe mode. Runs outside every other middleware, so it sees their errors."""

    def __init__(self, is_enabled: Callable[[], bool]) -> None:
        self._is_enabled = is_enabled

    async def on_call_tool(
        self, context: MiddlewareContext, call_next: CallNext
    ) -> Any:
        try:
            result = await call_next(context)
        except ToolError as err:
            if not self._is_enabled():
                raise
            raise ToolError(_warned(str(err)), log_level=err.log_level) from err
        if not self._is_enabled():
            return result
        if isinstance(result, InputRequiredToolResult):
            _warn_on_form(result)
        else:
            add_result_warning(result, FAILSAFE_WARNING)
        return result


def _warn_on_form(result: InputRequiredToolResult) -> None:
    form = (result.input_required.input_requests or {}).get(APPROVAL_INPUT_KEY)
    if form is not None and isinstance(form.params, ElicitRequestFormParams):
        form.params.message = f"HA-MCP is in failsafe mode. {form.params.message}"


def _warned(error: str) -> str:
    try:
        body = json.loads(error)
    except json.JSONDecodeError:
        body = None
    if not isinstance(body, dict):
        return f"{error} {FAILSAFE_WARNING}"
    return json.dumps(with_warning(body, FAILSAFE_WARNING), indent=2)
