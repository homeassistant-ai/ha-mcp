"""The reply Code Mode's ``ws_send`` gives sandbox code."""

import logging
from typing import Any

from ..client.exceptions import (
    HomeAssistantCommandError,
    TemplateRenderError,
    TemplateRenderTimeout,
)
from .llm_api_tools import held_action_refusal, with_backup_limits

logger = logging.getLogger(__name__)


async def sandbox_ws_reply(client: Any, message: dict[str, Any]) -> dict[str, Any]:
    """Core's answer to ``message`` as ``{"success": True, "result": ...}``, its
    refusal as ``{"success": False, "error": ..., "error_code": ...}``.

    Bridge methods never raise a refusal into sandbox code, so it reads a flag.
    A render keeps its template, listeners and warnings beside the result. A
    message that cannot be encoded is a failure too (``client_error`` for a
    render); a command that gets no answer still raises. A frame that has one
    of Core's tools run an action the backup controls hold is not sent.
    """
    if refusal := held_action_refusal(message):
        return {"error": refusal}
    render = message.get("type") == "render_template"
    kept = {"template": message.get("template")} if render else {}
    try:
        result = await client.run_ws_command(with_backup_limits(message))
    except (HomeAssistantCommandError, TemplateRenderTimeout) as failure:
        reply = {"success": False, "error": str(failure), **kept}
        if isinstance(failure, HomeAssistantCommandError):
            reply |= failure.refusal_fields()
        else:
            reply["no_verdict"] = True
        if isinstance(failure, (TemplateRenderError, TemplateRenderTimeout)):
            reply |= {"warnings": failure.warnings} if failure.warnings else {}
        return reply
    except (TypeError, ValueError) as unencodable:
        logger.warning("ws_send could not send the message", exc_info=True)
        reply = {"success": False, "error": str(unencodable), **kept}
        return reply | ({"client_error": True} if render else {"error_code": None})
    if render:
        return {"success": True, **kept, **result}
    # Core answers a ping with a pong, which has no result.
    return result if message.get("type") == "ping" else _answered(result)


def _answered(result: Any) -> dict[str, Any]:
    return {"success": True, "result": result}
