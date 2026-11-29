"""Requests through Cloudflare need the team's Access JWT for the app (#3256)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey

from ha_mcp.cloudflare_access import guard_middleware

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
# Tokens are minted and checked on one clock that starts at _NOW (tests/AGENTS.md
# rule 6); it ticks so the event loop keeps running.
pytestmark = pytest.mark.freeze_time(_NOW, tick=True)

_ISSUER = "https://myteam.cloudflareaccess.com"
_AUD = "aud-tag-of-the-app"
_KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})
# Same kid as the team's key, but Cloudflare does not publish it.
_FORGED_KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})


def _token(key: RSAKey = _KEY, **claims: Any) -> str:
    body = {"iss": _ISSUER, "aud": [_AUD], "exp": int(_NOW.timestamp()) + 300, **claims}
    return jwt.encode({"alg": "RS256", "kid": "k1"}, body, key)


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
    path: str = "/private_x",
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
        "path": path,
        "client": (peer, 40000),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    await app(scope, receive, send)
    return int(sent[0]["status"])


@pytest.mark.parametrize(
    "team_domain",
    [
        "myteam",
        "myteam.cloudflareaccess.com",
        "https://myteam.cloudflareaccess.com/",
        "MyTeam",
        "https://myteam.cloudflareaccess.com/cdn-cgi/access/certs",
    ],
)
async def test_tunnel_request_with_the_apps_token_is_served(team_domain: str) -> None:
    headers = {"CF-Ray": "1", "Cf-Access-Jwt-Assertion": _token()}
    assert await _status(headers, team_domain=team_domain) == 200


@pytest.mark.parametrize(
    "headers",
    [{"CF-Ray": "1"}, {"CF-Connecting-IP": "203.0.113.9"}],
    ids=["CF-Ray", "CF-Connecting-IP"],
)
async def test_tunnel_request_without_a_token_is_refused(
    headers: dict[str, str],
) -> None:
    assert await _status(headers) == 403


@pytest.mark.parametrize(
    ("key", "claims"),
    [
        (_KEY, {"aud": ["another-app"]}),
        (_KEY, {"iss": "https://x.cloudflareaccess.com"}),
        (_FORGED_KEY, {}),
    ],
    ids=["other app", "other team", "key the team does not publish"],
)
async def test_tunnel_request_with_a_token_not_for_this_app_is_refused(
    key: RSAKey, claims: dict[str, Any]
) -> None:
    headers = {"CF-Ray": "1", "Cf-Access-Jwt-Assertion": _token(key, **claims)}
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
    ("team_domain", "audience"),
    [("myteam", ""), ("", _AUD), ("https://[", _AUD)],
    ids=["no AUD", "no team", "team domain with no usable host"],
)
async def test_incomplete_access_settings_refuse_cloudflare_traffic(
    team_domain: str, audience: str
) -> None:
    """Checking the team without the AUD would admit any of its apps' tokens,
    and without a usable team there are no keys to check against."""
    headers = {"CF-Ray": "1", "Cf-Access-Jwt-Assertion": _token()}
    assert await _status(headers, team_domain, audience) == 403


def test_unconfigured_access_installs_no_guard() -> None:
    assert guard_middleware(" ", "") == []


async def test_refusal_log_cannot_be_split_by_the_request_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A decoded newline in the path must not start a forged log line."""
    with caplog.at_level(logging.WARNING, logger="ha_mcp.cloudflare_access"):
        await _status({"CF-Ray": "1"}, path="/x\nWARNING:forged")

    assert caplog.records
    assert all("\n" not in record.getMessage() for record in caplog.records)


async def test_lifespan_reaches_the_app_with_access_configured() -> None:
    """The guard sits in front of the app's startup, which carries no headers."""
    [(cls, args, kwargs)] = guard_middleware("myteam", _AUD, _cloudflare())
    started: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        started.append(scope["type"])

    async def receive() -> dict[str, Any]:
        return {"type": "lifespan.startup"}

    async def send(message: dict[str, Any]) -> None:
        return None

    await cls(app, *args, **kwargs)({"type": "lifespan"}, receive, send)

    assert started == ["lifespan"]
