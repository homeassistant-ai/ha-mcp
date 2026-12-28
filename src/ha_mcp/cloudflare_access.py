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
from urllib.parse import urlsplit

import httpx2
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from ._vendor.fastmcp.server.auth.providers.jwt import JWTVerifier
from .settings_ui import SUPERVISOR_INGRESS_IP

logger = logging.getLogger(__name__)

ASSERTION_HEADER = "cf-access-jwt-assertion"
# CF-Ray and CF-Connecting-IP are set by Cloudflare's edge on every HTTP request
# it proxies, and a client cannot strip them; the assertion is present only
# behind Access.
_CLOUDFLARE_HEADERS = ("cf-ray", "cf-connecting-ip", ASSERTION_HEADER)


def team_issuer(team_domain: str) -> str | None:
    """The Access issuer for a team name, host or URL; None when it has no host.

    A bare team name gets ``.cloudflareaccess.com``. Only the lowercased host
    is kept (no path or port), since Access issues ``iss`` as
    ``https://<host>`` in lowercase.
    """
    value = team_domain.strip()
    try:
        host = urlsplit(value if "://" in value else f"https://{value}").hostname
        if not host:
            return None
        if "." not in host:
            host = f"{host}.cloudflareaccess.com"
        return str(httpx2.URL(f"https://{host}")).rstrip("/")
    except ValueError, httpx2.InvalidURL:
        return None


def access_verifier(
    issuer: str, audience: str, http_client: httpx2.AsyncClient | None = None
) -> JWTVerifier:
    """A verifier for the team's Access JWTs issued to one application."""
    return JWTVerifier(
        jwks_uri=f"{issuer}/cdn-cgi/access/certs",
        issuer=issuer,
        audience=audience,
        algorithm="RS256",
        http_client=http_client,
    )


class CloudflareAccessGuard:
    """ASGI middleware refusing Cloudflare-borne requests without a valid JWT.

    ``verifier`` is ``None`` when the configuration is incomplete or invalid:
    every Cloudflare-borne request is then refused rather than let through
    unchecked. Install it ahead of the other middleware ``start.py`` passes,
    with uvicorn's proxy-header rewrite applied after it, so the ingress
    exemption reads the transport peer.
    """

    def __init__(self, app: Any, verifier: JWTVerifier | None) -> None:
        self._app = app
        self._verifier = verifier

    async def _refusal(self, headers: Headers, scope: Any) -> str | None:
        """Why the request is refused, or None when it may pass."""
        if not any(name in headers for name in _CLOUDFLARE_HEADERS):
            return None
        client = scope.get("client")
        if client and client[0] == SUPERVISOR_INGRESS_IP:
            return None
        if self._verifier is None:
            return "Cloudflare Access is not fully configured"
        token = headers.get(ASSERTION_HEADER)
        if not token:
            return "no Cloudflare Access token"
        access = await self._verifier.verify_token(token)
        # Access always sets exp; the shared verifier accepts a token without one.
        if access is None or access.expires_at is None:
            return (
                f"the token is not valid for {self._verifier.issuer} and the "
                f"configured AUD tag (signing keys: {self._verifier.jwks_uri})"
            )
        return None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        reason = await self._refusal(headers, scope)
        if reason is None:
            await self._app(scope, receive, send)
            return
        logger.warning(
            "Refused a request from Cloudflare to %r (CF-Ray %r): %s",
            scope.get("path"),
            headers.get("cf-ray"),
            reason,
        )
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse(
            {
                "error": "A valid Cloudflare Access token is required. If you "
                "signed in through Access, check the Cloudflare Access settings "
                "of the MCP server app (add-on) and its log."
            },
            status_code=403,
        )
        await response(scope, receive, send)


def guard_middleware(
    team_domain: str, audience: str, http_client: httpx2.AsyncClient | None = None
) -> list[Middleware]:
    """The guard for the configured team and application; none when both are unset.

    With one field missing, or a team domain with no usable host, the guard
    refuses every Cloudflare-borne request. ``http_client`` fetches the team's
    signing keys; by default a new client per fetch.
    """
    team_domain, audience = team_domain.strip(), audience.strip()
    if not team_domain and not audience:
        return []
    issuer = team_issuer(team_domain) if team_domain else None
    verifier = None
    if issuer and audience:
        verifier = access_verifier(issuer, audience, http_client)
        logger.info(
            "Cloudflare Access: requests through Cloudflare need a token from %s",
            issuer,
        )
    elif team_domain and not issuer:
        logger.error(
            "Cloudflare Access team domain %r has no usable host; every request "
            "that comes through Cloudflare is refused until it is fixed.",
            team_domain,
        )
    else:
        logger.error(
            "Cloudflare Access needs both the team domain and the application "
            "audience (AUD) tag; until both are set, every request that comes "
            "through Cloudflare is refused."
        )
    return [Middleware(CloudflareAccessGuard, verifier=verifier)]
