"""
Utility tools for Home Assistant MCP server.

Template and condition evaluation, and waiting for a trigger to fire. The log
tools that used to share this module are in ``tools_logs`` and its helpers, split
out under `.gemini/styleguide.md` § Tool Consolidation and Module Size.
"""

import asyncio
import logging
from typing import Annotated, Any, NoReturn

import anyio.lowlevel
from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.exceptions import http_failure_status
from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ..client.websocket_client import get_websocket_client
from ..error_wording import render_timed_out
from ..errors import ErrorCode, create_error_response
from .coercion import JSON_STRING_COERCION
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from .helpers import (
    core_error_message,
    exception_to_structured_error,
    extract_tool_error_message,
    log_tool_usage,
    raise_tool_error,
    ws_failure_code,
)
from .tool_hints import read_only_hints

logger = logging.getLogger(__name__)

WS_TEMPLATE_DIAGNOSE = "ha_mcp_tools/template_diagnose"

TEMPLATE_ERROR_SUGGESTIONS = [
    "Fix the template at the reported line, if one is given, then evaluate it again",
    "Use default values for missing data: {{ states('sensor.temp') | float(0) }}",
    "Verify entity_ids exist using ha_get_state() or ha_search()",
    "Pass values the template expects through 'variables'",
]

TEMPLATE_TIMEOUT_SUGGESTIONS = ["Simplify the template or raise 'timeout'"]

CONDITION_ERROR_SUGGESTIONS = [
    "Check the condition against the Home Assistant condition schema",
    "Verify entity_ids exist using ha_get_state() or ha_search()",
    "See ha_get_skill_guide for native condition examples",
]

TRIGGER_ERROR_SUGGESTIONS = [
    "Check the trigger against the Home Assistant trigger schema",
    "Verify entity_ids exist using ha_get_state() or ha_search()",
]

# What Core's test_condition and subscribe_trigger send for a condition or
# trigger they cannot use: a schema refusal, or a HomeAssistantError such as an
# unknown device or, for a condition, a state it cannot evaluate.
_CONFIG_REFUSALS = frozenset({"invalid_format", "home_assistant_error"})


def _raise_refusal(
    exc: HomeAssistantCommandError,
    context: dict[str, Any],
    config_suggestions: list[str],
) -> NoReturn:
    """A refused condition or trigger gets the schema advice; any other refusal,
    such as ``unauthorized`` from these admin-only commands, its own code."""
    is_config = exc.code in _CONFIG_REFUSALS
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_FAILED
            if is_config
            else ws_failure_code({"error_code": exc.code}),
            core_error_message(exc),
            context={**context, "ha_error_code": exc.code},
            suggestions=config_suggestions if is_config else None,
        )
    )


def _render_outcome(
    error: str,
    report_errors: bool,
    result: dict[str, Any],
    diagnosis: dict[str, Any] | None,
) -> tuple[str, bool]:
    """The error to report for a failed render, and whether it timed out."""
    if not result.get("no_verdict"):
        return error, False
    # HA sent no verdict. With report_errors it always sends one, so the render
    # outran the wait; without it, silence is how HA answers a failed render.
    # The in-process render, when there is one, is the only place the actual
    # outcome is known.
    if diagnosis is not None:
        if diagnosis.get("error"):
            return diagnosis["error"], False
        if diagnosis.get("stage") == "timeout":
            return error, True
    return error, report_errors


class UtilityTools:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def eval_template(
        self,
        template: str | None,
        condition: dict[str, Any] | str | None,
        trigger: dict[str, Any] | list[dict[str, Any]] | None,
        variables: dict[str, Any] | None,
        strict: bool,
        timeout: int,
        report_errors: bool,
        watch: bool = False,
    ) -> dict[str, Any]:
        if [template, condition, trigger].count(None) != 2:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "Provide exactly one of 'template', 'condition' or 'trigger'",
                    suggestions=[
                        "Use 'template' to render a Jinja2 template",
                        "Use 'condition' to test an automation condition",
                        "Use 'trigger' to wait for an automation trigger to fire",
                    ],
                )
            )
        try:
            if condition is not None and watch:
                return await self._watch_condition(condition, variables, timeout)
            if condition is not None:
                return await self._test_condition(condition, variables)
            if trigger is not None:
                return await self._wait_for_trigger(trigger, variables, timeout)
            assert template is not None
            return await self._render_template(
                template, variables, strict, timeout, report_errors
            )
        except ToolError:
            raise
        except Exception as e:
            suggestions = ["Check Home Assistant WebSocket connection"]

            if http_failure_status(e) == 403:
                template_hints = [
                    "  • Complex template triggering security filters",
                    "Try simplifying the template (remove newlines, reduce complexity)",
                    "Break complex templates into multiple simpler calls",
                ]
                suggestions = [
                    "The request was blocked (403 Forbidden) - this may be caused by:",
                    "  • Reverse proxy security rules (Apache, Nginx, Traefik)",
                    "  • Rate limiting from multiple simultaneous requests",
                    *(template_hints if template is not None else []),
                    "Use ha_report_issue to check Home Assistant logs for details",
                ] + suggestions

            context: dict[str, Any]
            if condition is not None:
                context = {"condition": condition}
            elif trigger is not None:
                context = {"trigger": trigger}
            else:
                context = {"template": template}
            exception_to_structured_error(e, context=context, suggestions=suggestions)
            raise  # unreachable: exception_to_structured_error always raises

    async def _render_template(
        self,
        template: str,
        variables: dict[str, Any] | None,
        strict: bool,
        timeout: int,
        report_errors: bool,
    ) -> dict[str, Any]:
        message: dict[str, Any] = {
            "type": "render_template",
            "template": template,
            "timeout": timeout,
            "report_errors": report_errors,
            "strict": strict,
        }
        if variables is not None:
            message["variables"] = variables

        result = await self._client.send_websocket_message(message)

        if result.get("success"):
            response: dict[str, Any] = {
                "success": True,
                "template": template,
                "result": result.get("result"),
                "listeners": result.get("listeners", {}),
            }
            if result.get("warnings"):
                response["warnings"] = result["warnings"]
            return response

        await self._raise_render_failure(
            template, variables, strict, timeout, report_errors, result
        )
        raise AssertionError("unreachable: _raise_render_failure always raises")

    async def _raise_render_failure(
        self,
        template: str,
        variables: dict[str, Any] | None,
        strict: bool,
        timeout: int,
        report_errors: bool,
        result: dict[str, Any],
    ) -> NoReturn:
        reported = result.get("error")
        error = reported if isinstance(reported, str) else "Template evaluation failed"
        context: dict[str, Any] = {"template": template}
        if result.get("error_code"):
            context["ha_error_code"] = result["error_code"]
        if result.get("warnings"):
            context["warnings"] = result["warnings"]

        if result.get("client_error"):
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    error,
                    context=context,
                    suggestions=["Check Home Assistant WebSocket connection"],
                )
            )
        if result.get("error_code") == "template_error" and render_timed_out(
            error, timeout
        ):
            # A second render would only time out again.
            raise_tool_error(
                create_error_response(
                    ErrorCode.TIMEOUT_OPERATION,
                    error,
                    context=context,
                    suggestions=TEMPLATE_TIMEOUT_SUGGESTIONS,
                )
            )

        try:
            diagnosis, unavailable = await self._diagnose_template(
                template, variables, strict, timeout
            )
        except ToolError as failed:
            # The lookup explains Home Assistant's rejection; the component's
            # own error is a note on it and never replaces it.
            diagnosis = None
            unavailable = f"line lookup failed: {extract_tool_error_message(failed)}"
        error, timed_out = _render_outcome(error, report_errors, result, diagnosis)
        if diagnosis is not None and isinstance(diagnosis.get("line"), int):
            context["line"] = diagnosis["line"]
            if diagnosis.get("source_line"):
                context["source_line"] = diagnosis["source_line"]
        elif unavailable:
            context["line_unavailable"] = unavailable

        raise_tool_error(
            create_error_response(
                ErrorCode.TIMEOUT_OPERATION
                if timed_out
                else ErrorCode.VALIDATION_FAILED,
                error,
                context=context,
                suggestions=(
                    TEMPLATE_TIMEOUT_SUGGESTIONS
                    if timed_out
                    else TEMPLATE_ERROR_SUGGESTIONS
                ),
            )
        )

    async def _diagnose_template(
        self,
        template: str,
        variables: dict[str, Any] | None,
        strict: bool,
        timeout: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Ask the ha_mcp_tools component where in the template the render fails.

        Home Assistant reports a template error without its line. The component
        renders the same template in-process, where the Jinja exception still
        carries it. Returns ``(diagnosis, None)``, or ``(None, reason)`` when a
        component could not answer; without the component both are ``None`` and the error stands as Home
        Assistant reported it.
        """
        caps = await get_component_caps(self._client)
        if not component_supports(caps):
            return None, None
        params: dict[str, Any] = {
            "template": template,
            "strict": strict,
            "timeout": timeout,
            # The component may spend up to ``timeout`` in its guarded render.
            "_wait_timeout": timeout + 10,
        }
        if variables is not None:
            params["variables"] = variables
        try:
            ws = await get_websocket_client(
                url=self._client.base_url,
                token=self._client.token,
                verify_ssl=getattr(self._client, "verify_ssl", None),
            )
            raw = await ws.send_command("ha_mcp_tools/template_diagnose", **params)
        except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
            if is_unknown_command(exc):
                invalidate_caps(self._client)
                component_failed(WS_TEMPLATE_DIAGNOSE, repr(exc), exc)
                return None, None
            logger.warning("ha_mcp_tools/template_diagnose failed: %r", exc)
            component_failed(WS_TEMPLATE_DIAGNOSE, f"refused: {exc!r}", exc)
            return None, f"line lookup failed: {exc}"
        except Exception as exc:
            logger.warning("ha_mcp_tools/template_diagnose unavailable", exc_info=True)
            component_failed(WS_TEMPLATE_DIAGNOSE, f"not answered: {exc!r}", exc)
            return None, f"line lookup failed: {exc}"
        diagnosis = raw.get("result")
        if not isinstance(diagnosis, dict):
            return None, "line lookup returned no diagnosis"
        return diagnosis, None

    async def _test_condition(
        self,
        condition: dict[str, Any] | str,
        variables: dict[str, Any] | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"condition": condition}
        if variables is not None:
            params["variables"] = variables
        ws = await get_websocket_client(
            url=self._client.base_url,
            token=self._client.token,
            verify_ssl=getattr(self._client, "verify_ssl", None),
        )
        try:
            response = await ws.send_command("test_condition", **params)
        except HomeAssistantCommandError as exc:
            _raise_refusal(exc, {"condition": condition}, CONDITION_ERROR_SUGGESTIONS)
        # Core's own reply, whole: `result`, and `template_errors` when checking
        # a template condition hit one.
        return {
            **(response.get("result") or {}),
            "success": True,
            "condition": condition,
        }

    async def _watch_condition(
        self,
        condition: dict[str, Any] | str,
        variables: dict[str, Any] | None,
        timeout: int,
    ) -> dict[str, Any]:
        """Core's ``subscribe_condition``, as the automation editor's live
        condition indicator uses it: every result Core sends within ``timeout``."""
        params: dict[str, Any] = {"condition": condition}
        if variables is not None:
            params["variables"] = variables
        ws = await get_websocket_client(
            url=self._client.base_url,
            token=self._client.token,
            verify_ssl=getattr(self._client, "verify_ssl", None),
        )
        try:
            subscription, queue = await ws.subscribe_command(
                "subscribe_condition", **params
            )
        except HomeAssistantCommandError as exc:
            _raise_refusal(exc, {"condition": condition}, CONDITION_ERROR_SUGGESTIONS)
        results: list[Any] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            while (remaining := deadline - loop.time()) > 0:
                message = await asyncio.wait_for(queue.get(), timeout=remaining)
                results.append(message.get("event"))
        except TimeoutError:
            pass  # The watch ends at its deadline.
        except asyncio.QueueShutDown:
            raise HomeAssistantConnectionError(
                "The connection to Home Assistant closed while watching the condition"
            ) from None
        finally:
            await ws.release_subscription(subscription)
        # The release holds back a cancellation that arrives during it.
        await anyio.lowlevel.checkpoint()
        return {
            "success": True,
            "condition": condition,
            "timeout": timeout,
            "results": results,
        }

    async def _wait_for_trigger(
        self,
        trigger: dict[str, Any] | list[dict[str, Any]],
        variables: dict[str, Any] | None,
        timeout: int,
    ) -> dict[str, Any]:
        """Core's ``subscribe_trigger``, as the automation editor's "triggered"
        indicator uses it: the variables of the first firing within ``timeout``."""
        params: dict[str, Any] = {"trigger": trigger}
        if variables is not None:
            params["variables"] = variables
        ws = await get_websocket_client(
            url=self._client.base_url,
            token=self._client.token,
            verify_ssl=getattr(self._client, "verify_ssl", None),
        )
        try:
            subscription, queue = await ws.subscribe_command(
                "subscribe_trigger", **params
            )
        except HomeAssistantCommandError as exc:
            _raise_refusal(exc, {"trigger": trigger}, TRIGGER_ERROR_SUGGESTIONS)
        try:
            message = await asyncio.wait_for(queue.get(), timeout=timeout)
        except TimeoutError:
            message = None
        except asyncio.QueueShutDown:
            # The socket closed: the trigger stopped listening, which is not
            # the same as not firing.
            raise HomeAssistantConnectionError(
                "The connection to Home Assistant closed while waiting for the trigger"
            ) from None
        finally:
            await ws.release_subscription(subscription)
        await anyio.lowlevel.checkpoint()
        # Core's event, whole (`variables`, `context`), beside our own keys.
        return {
            "variables": None,
            **((message or {}).get("event") or {}),
            "success": True,
            "trigger": trigger,
            "triggered": message is not None,
            "timeout": timeout,
        }


def register_utility_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register Home Assistant utility tools."""
    tools = UtilityTools(client)

    @mcp.tool(
        tags={"Utilities"},
        annotations=read_only_hints("Evaluate Template", open_world=False),
    )
    @log_tool_usage
    async def ha_eval_template(
        template: Annotated[
            str | None,
            Field(
                description="Jinja2 template to render. Omit when using 'condition' or 'trigger'."
            ),
        ] = None,
        condition: Annotated[
            dict[str, Any] | str | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Automation condition to test instead of a template, sent to "
                    "Home Assistant as written, e.g. {'condition': 'numeric_state', "
                    "'entity_id': 'sensor.temp', 'above': 20}. Test several at "
                    "once with {'condition': 'and', 'conditions': [...]}. Returns Home "
                    "Assistant's result, with its template_errors when a template "
                    "condition hit one."
                )
            ),
        ] = None,
        trigger: Annotated[
            dict[str, Any] | list[dict[str, Any]] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Automation trigger to wait for instead of a template, as "
                    'the automation editor\'s "triggered" indicator does, e.g. '
                    "{'trigger': 'state', 'entity_id': 'binary_sensor.door', "
                    "'to': 'on'}. Returns the first firing's variables and context, "
                    "or triggered=false when it did not fire within timeout. "
                    "Needs an admin token. Core refuses an invalid trigger. One "
                    "that fails to attach, or fires with data Core cannot send, "
                    "is only logged by Core and reads as triggered=false (check "
                    "ha_get_logs); so do an empty list and a trigger with enabled: "
                    "false, which never fire."
                )
            ),
        ] = None,
        variables: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Variables available to the template, condition or the "
                    "trigger's own templates, e.g. sample trigger data for a "
                    "template or condition: {'trigger': {'to_state': {'state': "
                    "'on'}}}. Home Assistant takes none for a watched condition."
                )
            ),
        ] = None,
        strict: Annotated[
            bool,
            Field(
                description=(
                    "Template only: fail on undefined variables instead of "
                    "rendering them as empty (reported in warnings when "
                    "report_errors is on)"
                )
            ),
        ] = False,
        timeout: Annotated[
            int,
            Field(
                ge=1,
                le=60,
                description=(
                    "Template: maximum render time in seconds. Trigger, or a "
                    "condition with watch: how long to listen, echoed in the "
                    "reply; the 3 s default is too short for a wait on a person, "
                    "e.g. pass 60."
                ),
            ),
        ] = 3,
        watch: Annotated[
            bool,
            Field(
                description=(
                    "Condition only: keep listening for timeout seconds, as the "
                    "automation editor's live condition indicator does, and return "
                    "every result Home Assistant sends in `results`: the current "
                    "one first, then one each time it changes."
                )
            ),
        ] = False,
        report_errors: Annotated[
            bool,
            Field(
                description=(
                    "Template only: have Home Assistant report render errors and "
                    "warnings. With false, a failed render is only written to "
                    "Home Assistant's log."
                )
            ),
        ] = True,
    ) -> dict[str, Any]:
        """Execute a Jinja2 template render, an automation condition check, or a trigger wait, in Home Assistant.

        Renders templates with Home Assistant's template engine (all states,
        functions and filters available), checks a condition block the way
        an automation would and returns true/false, or listens for a trigger
        definition to fire without storing it.

        When NOT to use: a plain single-entity value is ha_get_state /
        ha_search. Templates in automation `condition:` / `trigger:` positions
        or templated action names: prefer native constructs, which are validated
        at config load, where a template only errors at runtime and a non-truthy
        render is silently false — see ha_get_skill_guide for the anti-pattern
        list. Test the native condition here with `condition`, the native
        trigger with `trigger`.

        When to use: any one-shot answer DERIVED from current HA state (an
        average across sensors, a count of entities matching a condition, a
        rendered message with live values), and testing a template or condition
        before embedding it in an automation. One render beats fetching N states
        and doing the math yourself. A trigger wait shows whether a trigger
        fires, e.g. while the user presses the button.

        Results: a render that works but hits something suspect (an undefined
        variable, a missing attribute) still returns its result with the
        messages in `warnings`; strict=true makes those hard errors. A failed
        render returns Home Assistant's error text and, with the ha_mcp_tools
        component installed, the template `line` and `source_line` it failed on
        when the error names one.

        EXAMPLES:
        - ha_eval_template(template="{{ states.light | selectattr('state', 'eq', 'on') | list | count }}")
        - ha_eval_template(template="Hello {{ name }}", variables={"name": "Alice"})
        - ha_eval_template(condition={"condition": "numeric_state", "entity_id": "sensor.temperature", "above": 20})
        - ha_eval_template(condition="{{ is_state('sun.sun', 'above_horizon') }}")
        - ha_eval_template(condition={"condition": "state", "entity_id": "binary_sensor.door", "state": "on"}, watch=True, timeout=30)
        - ha_eval_template(trigger={"trigger": "state", "entity_id": "binary_sensor.door", "to": "on"}, timeout=60)
        """
        return await tools.eval_template(
            template,
            condition,
            trigger,
            variables,
            strict,
            timeout,
            report_errors,
            watch,
        )
