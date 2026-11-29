"""Require a Cloudflare Access JWT on app requests that came through Cloudflare.

With the app behind a Cloudflare Tunnel and an Access application (#3256),
Access forwards each request it admits with a signed ``Cf-Access-Jwt-Assertion``,
and its Managed OAuth requires the origin to check it. A request carrying a
header Cloudflare's edge sets must hold a valid JWT for the configured team and
application. Local-network clients never pass Cloudflare and keep the secret
path as their credential; Home Assistant ingress, which may forward those
headers from a Cloudflare-proxied frontend, is exempt by its transport peer.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx2
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from ._vendor.fastmcp.server.auth.providers.jwt import JWTVerifier
from .settings_ui import SUPERVISOR_INGRESS_IP

logger = logging.getLogger(__name__)

ASSERTION_HEADER = "cf-access-jwt-assertion"
# Set by Cloudflare's edge on every request it proxies; a client cannot drop them.
_CLOUDFLARE_HEADERS = ("cf-ray", "cf-connecting-ip", ASSERTION_HEADER)


def team_issuer(team_domain: str) -> str:
    """``https://<team>.cloudflareaccess.com`` from a team name, host or URL."""
    host = team_domain.strip().removeprefix("https://").removeprefix("http://")
    host = host.strip("/")
    if "." not in host:
        host = f"{host}.cloudflareaccess.com"
    return f"https://{host}"


def access_verifier(
    team_domain: str, audience: str, http_client: httpx2.AsyncClient | None = None
) -> JWTVerifier:
    """A verifier for the team's Access JWTs issued to one application."""
    issuer = team_issuer(team_domain)
    return JWTVerifier(
        jwks_uri=f"{issuer}/cdn-cgi/access/certs",
        issuer=issuer,
        audience=audience.strip(),
        algorithm="RS256",
        http_client=http_client,
    )


class CloudflareAccessGuard:
    """ASGI middleware refusing Cloudflare-borne requests without a valid JWT.

    ``verifier`` is ``None`` when the configuration is incomplete: every
    Cloudflare-borne request is then refused rather than let through
    unchecked. Install it outermost, with uvicorn's proxy-header rewrite
    applied after it, so the ingress exemption reads the transport peer.
    """

    def __init__(self, app: Any, verifier: JWTVerifier | None) -> None:
        self._app = app
        self._verifier = verifier

    async def _admitted(self, scope: Any) -> bool:
        headers = Headers(scope=scope)
        if not any(name in headers for name in _CLOUDFLARE_HEADERS):
            return True
        client = scope.get("client")
        if client and client[0] == SUPERVISOR_INGRESS_IP:
            return True
        token = headers.get(ASSERTION_HEADER)
        if self._verifier is None or not token:
            return False
        access = await self._verifier.verify_token(token)
        # Access always sets exp; the shared verifier accepts a token without one.
        return access is not None and access.expires_at is not None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket") or await self._admitted(scope):
            await self._app(scope, receive, send)
            return
        logger.warning(
            "Refused a request from Cloudflare to %s: no valid Cloudflare Access "
            "token for the configured team and application",
            scope.get("path"),
        )
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse(
            {"error": "A valid Cloudflare Access token is required."},
            status_code=403,
        )
        await response(scope, receive, send)


def guard_middleware(
    team_domain: str, audience: str, http_client: httpx2.AsyncClient | None = None
) -> list[Middleware]:
    """The guard for the configured team and application; none when unset.

    ``http_client`` fetches the team's signing keys; by default a new client
    per fetch.
    """
    team_domain, audience = team_domain.strip(), audience.strip()
    if not team_domain and not audience:
        return []
    verifier = None
    if team_domain and audience:
        verifier = access_verifier(team_domain, audience, http_client)
        logger.info(
            "Cloudflare Access: requests through Cloudflare need a token from %s",
            team_issuer(team_domain),
        )
    else:
        logger.error(
            "Cloudflare Access needs both the team domain and the application "
            "audience (AUD) tag; until both are set, every request that comes "
            "through Cloudflare is refused."
        )
    return [Middleware(CloudflareAccessGuard, verifier=verifier)]
