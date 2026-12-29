"""Core's own auth endpoints, answering a request the scoped OAuth views took."""

from __future__ import annotations

from aiohttp import web
from homeassistant.components.http import const as http_const

# Core's body limit for its anonymous endpoints. The scoped views read the form
# before core's handler can apply it, so they carry it too. Core before 2026.11
# has none, and the Webhook Proxy app still installs there.
MAX_BODY_SIZE: int | None = getattr(http_const, "MAX_UNAUTHENTICATED_BODY_SIZE", None)


async def answer_with_core(request: web.Request, path: str) -> web.StreamResponse:
    """Let core's own ``path`` handler answer the client's request as it came.

    Not a redirect: some clients never follow one on a token request (#3045,
    #3561). Not a forward either: core would see this server's address, and its
    failed-login bans, trusted_networks check and last_used_ip all read
    ``request.remote`` (#2213).
    """
    handler = next(
        route.handler
        for resource in request.app.router.resources()
        if resource.canonical == path
        for route in resource
        if route.method == "POST"
    )
    return await handler(request)
