"""Requests through Cloudflare need the team's Access JWT for the app (#3256)."""

from __future__ import annotations

import time
from typing import Any

import httpx2
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey

from ha_mcp.cloudflare_access import guard_middleware

_ISSUER = "https://myteam.cloudflareaccess.com"
_AUD = "aud-tag-of-the-app"
_KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})


def _token(**claims: Any) -> str:
    body = {"iss": _ISSUER, "aud": [_AUD], "exp": int(time.time()) + 300, **claims}
    return jwt.encode({"alg": "RS256", "kid": "k1"}, body, _KEY)


def _cloudflare() -> httpx2.AsyncClient:
    """Cloudflare's key endpoint for the team; any other URL is a 404."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) != f"{_ISSUER}/cdn-cgi/access/certs":
            return httpx2.Response(404)
        return httpx2.Response(200, json={"keys": [_KEY.as_dict(private=False)]})

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


async def _status(
    headers: dict[str, str],
    team_domain: str = "myteam",
    audience: str = _AUD,
    peer: str = "172.30.33.4",
) -> int:
    """The response status the guarded app gives; 200 when it reached the app."""
    middleware = guard_middleware(team_domain, audience, _cloudflare())

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    for cls, args, kwargs in reversed(middleware):
        app = cls(app, *args, **kwargs)
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request"}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/private_x",
        "client": (peer, 40000),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    await app(scope, receive, send)
    return int(sent[0]["status"])


@pytest.mark.parametrize(
    "team_domain",
    ["myteam", "myteam.cloudflareaccess.com", "https://myteam.cloudflareaccess.com/"],
)
async def test_tunnel_request_with_the_apps_token_is_served(team_domain: str) -> None:
    headers = {"CF-Ray": "1", "Cf-Access-Jwt-Assertion": _token()}
    assert await _status(headers, team_domain=team_domain) == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"CF-Ray": "1"},
        {"CF-Connecting-IP": "203.0.113.9"},
        {"CF-Ray": "1", "Cf-Access-Jwt-Assertion": _token(aud=["another-app"])},
        {
            "CF-Ray": "1",
            "Cf-Access-Jwt-Assertion": _token(iss="https://x.cloudflareaccess.com"),
        },
        {"CF-Ray": "1", "Cf-Access-Jwt-Assertion": _token(exp=int(time.time()) - 60)},
        {"CF-Ray": "1", "Cf-Access-Jwt-Assertion": "not-a-jwt"},
    ],
    ids=[
        "no token",
        "no token, other edge header",
        "other app",
        "other team",
        "expired",
        "garbage",
    ],
)
async def test_tunnel_request_without_a_valid_token_is_refused(
    headers: dict[str, str],
) -> None:
    assert await _status(headers) == 403


async def test_token_without_expiry_is_refused() -> None:
    """Access always sets exp; one without it was not minted by Access."""
    body = {"iss": _ISSUER, "aud": [_AUD]}
    token = jwt.encode({"alg": "RS256", "kid": "k1"}, body, _KEY)
    assert await _status({"CF-Ray": "1", "Cf-Access-Jwt-Assertion": token}) == 403


async def test_local_network_request_keeps_using_the_secret_path() -> None:
    assert await _status({}) == 200


async def test_ingress_forwarding_cloudflare_headers_is_served() -> None:
    """HA behind a Cloudflare-proxied frontend forwards CF headers through ingress."""
    assert await _status({"CF-Ray": "1"}, peer="172.30.32.2") == 200


@pytest.mark.parametrize(
    ("team_domain", "audience"), [("myteam", ""), ("", _AUD)], ids=["no AUD", "no team"]
)
async def test_half_configured_access_refuses_cloudflare_traffic(
    team_domain: str, audience: str
) -> None:
    """Checking the team without the AUD would admit any of its apps' tokens."""
    headers = {"CF-Ray": "1", "Cf-Access-Jwt-Assertion": _token()}
    assert await _status(headers, team_domain, audience) == 403


def test_unconfigured_access_installs_no_guard() -> None:
    assert guard_middleware(" ", "") == []
