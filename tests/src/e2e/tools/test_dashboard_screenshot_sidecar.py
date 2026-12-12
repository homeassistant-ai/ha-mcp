"""Container/Docker-lane E2E for the dashboard screenshot sidecar path.

The inaddon lane (``haos_only/test_dashboard_screenshot_addon.py``) exercises
Puppet Supervisor discovery and app lifecycle against a lightweight mock
engine. This module covers the **Docker / Container deployment** through the
explicit ``HAMCP_DASHBOARD_SCREENSHOT_ENGINE_URL`` path and exercises WPE
Supervisor discovery through a mock Supervisor response. Neither lane runs
real Chromium: that exercises the separate engine, not ha-mcp.

A faithful FAKE engine stands in for ha-puppet, mirroring the real engine's
HTTP contract so the capture client is exercised against the same wire shape it
will hit in production: ``GET /<dashboard-path>?viewport=WxH&zoom=N&wait=ms&
format=...`` returning a matching native image body sized to the requested viewport.
For ``WIDTHxauto``, the fake uses a deterministic simulated content height.
What is covered end-to-end here:

* explicit-URL and WPE Supervisor-discovery branches + the httpx capture
  client + the request contract (asserted: the engine received viewport and
  format parameters);
* ``ha_get_dashboard_screenshot`` returning an image;
* ``include_screenshot`` / ``return_screenshot`` on the dashboard config tools
  (the HA-dependent create-and-see path).

Beta gating is the real production gate (``ENABLE_BETA_FEATURES`` master +
``HAMCP_ENABLE_DASHBOARD_SCREENSHOT`` sub-flag); the tool is only registered
when both are on, same as for end users. The engine's *failure* degradation
(feature off / engine unreachable → warning, never breaks the op) is pinned by
the unit tests in ``tests/src/unit/dashboard/test_dashboard_screenshot_*.py``.

``container_only``: the test builds an in-process MCP server, which the inaddon
lane does not have (it already covers the real engine), and the external-HAOS
lane would only duplicate this.
"""

from __future__ import annotations

import base64
import json
import struct
import threading
import zlib
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from test_constants import TEST_TOKEN

from ha_mcp._vendor.fastmcp import Client
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.server import HomeAssistantSmartMCPServer

from ..utilities.assertions import safe_call_tool

pytestmark = [pytest.mark.container_only]

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_AUTO_CONTENT_HEIGHT = 1733


# ---------------------------------------------------------------------------
# Faithful fake engine — same HTTP contract as ha-puppet's ingress port.
# ---------------------------------------------------------------------------


def _make_png(width: int, height: int) -> bytes:
    """Build a real, minimal PNG of the requested size (8-bit RGB, black).

    Faithful to the engine, which returns a PNG sized to the viewport — so the
    capture client and PNG-header parsing exercise a genuine image, not a stub.
    """

    def _chunk(typ: bytes, data: bytes) -> bytes:
        body = typ + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (
        _PNG_MAGIC
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


def _make_bmp(width: int, height: int) -> bytes:
    """Build a valid 24-bit BMP with the requested dimensions."""
    row_size = (width * 3 + 3) & ~3
    pixel_data = b"\x00" * (row_size * height)
    file_size = 14 + 40 + len(pixel_data)
    file_header = b"BM" + struct.pack("<IHHI", file_size, 0, 0, 54)
    info_header = struct.pack(
        "<IIIHHIIIIII",
        40,
        width,
        height,
        1,
        24,
        0,
        len(pixel_data),
        2835,
        2835,
        0,
        0,
    )
    return file_header + info_header + pixel_data


class _FakeEngine:
    """A running fake screenshot engine; records the requests it served."""

    def __init__(self) -> None:
        recorded: list[dict[str, Any]] = []
        self.requests = recorded

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                params = {
                    k: v[0]
                    for k, v in parse_qs(parsed.query, keep_blank_values=True).items()
                }
                recorded.append({"path": parsed.path, "params": params})
                viewport = params.get("viewport", "1280x800")
                if params.get("lang") == "e2e-partial" and viewport.startswith("1280x"):
                    self.send_error(504, "deterministic desktop failure")
                    return
                if params.get("lang") == "e2e-bad-magic":
                    image = b"<html>not an image</html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(image)))
                    self.end_headers()
                    self.wfile.write(image)
                    return
                try:
                    width_text, height_text = viewport.split("x")
                    width = int(width_text)
                    height = (
                        _AUTO_CONTENT_HEIGHT
                        if height_text.lower() == "auto"
                        else int(height_text)
                    )
                except ValueError:
                    self.send_error(400, "bad viewport")
                    return
                if params.get("lang") == "e2e-legacy" and height_text.lower() == (
                    "auto"
                ):
                    self.send_error(400, "legacy engine rejects auto height")
                    return
                image_format = params.get("format", "png")
                if image_format == "png":
                    image = _make_png(width, height)
                    mime_type = "image/png"
                elif image_format == "bmp":
                    image = _make_bmp(width, height)
                    mime_type = "image/bmp"
                else:
                    self.send_error(400, "unsupported test format")
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime_type)
                self.send_header("Content-Length", str(len(image)))
                self.end_headers()
                self.wfile.write(image)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return  # silence test-server request logging

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self) -> str:
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}"


@pytest.fixture
def fake_engine():
    engine = _FakeEngine()
    engine.start()
    try:
        yield engine
    finally:
        engine.stop()


@pytest.fixture
async def screenshot_mcp_client(
    ha_container_with_fresh_config: Any, fake_engine: _FakeEngine, monkeypatch
):
    """HA-MCP Server with the screenshot beta feature enabled.

    Mirrors the production gate: both the master beta flag and the
    dashboard-screenshot sub-flag must be on for the tool to register. Points
    the engine at the fake sidecar via the explicit-URL env var (the Docker
    deployment path), then rebuilds the settings cache so a fresh server picks
    the flags up.
    """
    import ha_mcp.config

    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")
    monkeypatch.setenv("HAMCP_ENABLE_DASHBOARD_SCREENSHOT", "true")
    monkeypatch.setenv("HAMCP_DASHBOARD_SCREENSHOT_ENGINE_URL", fake_engine.url)
    # Force a settings re-read so the freshly-built server sees the flags.
    ha_mcp.config._settings = None

    container_info = ha_container_with_fresh_config
    client = HomeAssistantClient(
        base_url=container_info["base_url"],
        token=container_info.get("token", TEST_TOKEN),
    )
    server = HomeAssistantSmartMCPServer(client=client)
    mcp_client = Client(server.mcp)
    try:
        async with mcp_client:
            yield mcp_client
    finally:
        await client.close()
        # monkeypatch reverts the env; drop the cached settings so later
        # tests don't observe the screenshot flags.
        ha_mcp.config._settings = None


# ---------------------------------------------------------------------------
# Image helpers
# ---------------------------------------------------------------------------


def _extract_png_bytes(result: Any) -> bytes | None:
    content = getattr(result, "content", None)
    if not content:
        return None
    for block in content:
        data = getattr(block, "data", None)
        if isinstance(data, str):
            try:
                return base64.b64decode(data)
            except ValueError, TypeError:
                continue
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
    return None


def _image_blocks(result: Any) -> list[Any]:
    """Return native MCP image content blocks in their transport order."""
    return [
        block
        for block in (getattr(result, "content", None) or [])
        if getattr(block, "type", None) == "image"
    ]


def _png_dimensions(data: bytes) -> tuple[int, int]:
    assert data[:8] == _PNG_MAGIC, f"not a PNG (magic={data[:8]!r})"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _parse_payload(result: Any) -> dict[str, Any]:
    """Pull the structured JSON payload out of an MCP tool result."""
    from ..utilities.assertions import parse_mcp_result

    return parse_mcp_result(result)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_tool_registered_only_with_flags(
    screenshot_mcp_client: Client,
) -> None:
    """The opt-in tool registers when both beta flags are on (production gate)."""
    tools = {t.name for t in await screenshot_mcp_client.list_tools()}
    assert "ha_get_dashboard_screenshot" in tools, (
        "ha_get_dashboard_screenshot should be registered when "
        "ENABLE_BETA_FEATURES + HAMCP_ENABLE_DASHBOARD_SCREENSHOT are set"
    )


async def test_get_dashboard_screenshot_returns_png(
    screenshot_mcp_client: Client, fake_engine: _FakeEngine
) -> None:
    """ha_get_dashboard_screenshot resolves the explicit engine URL, calls the
    sidecar with the documented request contract, and returns a sized PNG."""
    result = await screenshot_mcp_client.call_tool(
        "ha_get_dashboard_screenshot",
        {"dashboard_path": "lovelace/0", "width": 1024, "height": 768},
    )
    png = _extract_png_bytes(result)
    assert png is not None, (
        f"no image content returned: {getattr(result, 'content', result)!r}"
    )
    assert _png_dimensions(png) == (1024, 768)

    # Faithfulness: the engine actually received the request the real engine
    # expects (path + viewport + format crossed the wire).
    assert fake_engine.requests, "fake engine received no request"
    last = fake_engine.requests[-1]
    assert last["path"].endswith("lovelace/0"), last["path"]
    assert last["params"].get("viewport") == "1024x768", last["params"]
    assert last["params"].get("format") == "png", last["params"]


async def test_wpe_supervisor_discovery_returns_dashboard_image(
    screenshot_mcp_client: Client,
    fake_engine: _FakeEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Supervisor discovery selects the verified WPE app and renders via MCP."""
    import httpx

    import ha_mcp.config
    from ha_mcp.dashboard_screenshot import provision
    from ha_mcp.tools import app_supervisor_calls

    engine_port = urlparse(fake_engine.url).port
    assert engine_port is not None
    monkeypatch.setattr(
        provision,
        "_SUPPORTED_ENGINES",
        tuple(
            replace(profile, port=engine_port)
            if profile.name == "WPE Screenshot Engine"
            else profile
            for profile in provision._SUPPORTED_ENGINES
        ),
    )
    monkeypatch.delenv("HAMCP_DASHBOARD_SCREENSHOT_ENGINE_URL")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "test-supervisor-token")
    ha_mcp.config._settings = None

    addons = {
        "result": "ok",
        "data": {"addons": [{"slug": "test_wpe_screenshot_engine"}]},
    }
    engine_info = {
        "result": "ok",
        "data": {
            "name": "WPE Screenshot Engine",
            "state": "started",
            "hostname": "127.0.0.1",
            "schema": [
                {"name": "home_assistant_url"},
                {"name": "home_assistant_token"},
                {"name": "dashboard_path"},
            ],
            "options": {
                "home_assistant_url": "http://homeassistant:8123",
                "home_assistant_token": "not-used-by-discovery",
                "dashboard_path": "lovelace/energy",
            },
        },
    }

    def supervisor_response(request: httpx.Request) -> httpx.Response:
        payload = {
            "/addons": addons,
            "/addons/test_wpe_screenshot_engine/info": engine_info,
        }.get(request.url.path)
        if payload is None:
            return httpx.Response(404, request=request)
        return httpx.Response(200, json=payload, request=request)

    monkeypatch.setattr(
        app_supervisor_calls,
        "make_supervisor_httpx_client",
        lambda **kwargs: httpx.AsyncClient(
            base_url="http://supervisor",
            transport=httpx.MockTransport(supervisor_response),
            timeout=kwargs["timeout"],
        ),
    )

    result = await screenshot_mcp_client.call_tool(
        "ha_get_dashboard_screenshot",
        {"dashboard_path": "lovelace/0", "width": 640, "height": 480},
    )

    image = _extract_png_bytes(result)
    assert image is not None
    assert _png_dimensions(image) == (640, 480)
    assert fake_engine.requests[-1]["path"].endswith("/lovelace/0")
    assert fake_engine.requests[-1]["params"]["viewport"] == "640x480"


async def test_non_png_format_survives_full_mcp_transport(
    screenshot_mcp_client: Client, fake_engine: _FakeEngine
) -> None:
    """A non-PNG engine response keeps its MIME and bytes through FastMCP."""
    result = await screenshot_mcp_client.call_tool(
        "ha_get_dashboard_screenshot",
        {
            "dashboard_path": "lovelace/0",
            "width": 64,
            "height": 64,
            "image_format": "bmp",
        },
    )

    images = _image_blocks(result)
    assert len(images) == 1
    assert images[0].mime_type == "image/bmp"
    raw = base64.b64decode(images[0].data)
    assert raw[:2] == b"BM"
    assert struct.unpack("<II", raw[18:26]) == (64, 64)
    assert fake_engine.requests[-1]["params"]["format"] == "bmp"


async def test_structured_named_view_returns_ordered_responsive_images(
    screenshot_mcp_client: Client, fake_engine: _FakeEngine
) -> None:
    """Structured addressing and preset batching survive the full MCP stack."""
    url_path = "screenshot-responsive-e2e"
    config = {
        "views": [
            {
                "title": "Home",
                "path": "home",
                "cards": [{"type": "markdown", "content": "# Responsive"}],
            }
        ]
    }
    try:
        setup = _parse_payload(
            await screenshot_mcp_client.call_tool(
                "ha_config_set_dashboard",
                {"url_path": url_path, "config": config, "title": "Responsive"},
            )
        )
        assert setup.get("success"), f"dashboard create failed: {setup}"
        assert setup["render_paths"][0]["url_path"] == url_path
        assert setup["render_paths"][0]["view_path"] == "home"
        request_count = len(fake_engine.requests)

        result = await screenshot_mcp_client.call_tool(
            "ha_get_dashboard_screenshot",
            {
                "url_path": url_path,
                "view_path": "home",
                "viewport_presets": ["mobile", "desktop"],
                # A seeded theme: a name Home Assistant does not list is refused.
                "theme": "Test Theme A",
                "dark_mode": True,
                "language": "de",
                "wait_ms": 17,
            },
        )
        payload = _parse_payload(result)
        images = _image_blocks(result)

        assert len(images) == 2
        assert payload["render_path"] == f"{url_path}/home"
        assert payload["stable_addressing"] is True
        assert payload["screenshot_count"] == 2
        assert [item["content_index"] for item in payload["screenshots"]] == [0, 1]
        assert [item["viewport"]["preset"] for item in payload["screenshots"]] == [
            "mobile",
            "desktop",
        ]

        requests = fake_engine.requests[request_count:]
        assert [request["params"]["viewport"] for request in requests] == [
            "390x844",
            "1280x800",
        ]
        assert all(request["path"].endswith(f"{url_path}/home") for request in requests)
        assert all(request["params"]["theme"] == "Test Theme A" for request in requests)
        assert any("defines no dark mode" in w for w in payload["warnings"])
        assert all(request["params"]["dark"] == "" for request in requests)
        assert all(request["params"]["lang"] == "de" for request in requests)
        assert all(request["params"]["wait"] == "17" for request in requests)
    finally:
        await safe_call_tool(
            screenshot_mcp_client, "ha_config_delete_dashboard", {"url_path": url_path}
        )


async def test_partial_responsive_batch_survives_full_mcp_transport(
    screenshot_mcp_client: Client,
) -> None:
    """One engine failure retains the other native image and ordered context."""
    result = await screenshot_mcp_client.call_tool(
        "ha_get_dashboard_screenshot",
        {
            "dashboard_path": "lovelace/0",
            "viewport_presets": ["mobile", "desktop"],
            "language": "e2e-partial",
        },
    )

    payload = _parse_payload(result)
    images = _image_blocks(result)
    assert len(images) == 1
    assert payload["partial"] is True
    assert payload["screenshot_count"] == 1
    assert payload["screenshots"][0]["viewport"]["preset"] == "mobile"
    assert payload["screenshot_failures"][0]["capture_index"] == 1
    assert payload["screenshot_failures"][0]["preset"] == "desktop"
    assert payload["screenshot_failures"][0]["error"]["code"] == ("SERVICE_CALL_FAILED")


async def test_mislabeled_engine_body_is_rejected_through_mcp(
    screenshot_mcp_client: Client,
) -> None:
    with pytest.raises(ToolError) as exc_info:
        await screenshot_mcp_client.call_tool(
            "ha_get_dashboard_screenshot",
            {"dashboard_path": "lovelace/0", "language": "e2e-bad-magic"},
        )

    payload = json.loads(str(exc_info.value))
    assert payload["success"] is False
    assert payload["error"]["code"] == "SERVICE_CALL_FAILED"
    assert payload["all_captures_failed"] is True
    assert payload["screenshot_failures"][0]["received_signature_hex"]


async def test_full_page_requests_native_auto_height(
    screenshot_mcp_client: Client, fake_engine: _FakeEngine
) -> None:
    """full_page=True uses the content-sized WIDTHxauto request."""
    result = await screenshot_mcp_client.call_tool(
        "ha_get_dashboard_screenshot",
        {
            "dashboard_path": "lovelace/0",
            "width": 1024,
            "height": 200,
            "full_page": True,
        },
    )
    png = _extract_png_bytes(result)
    assert png is not None, "full_page render returned no image"
    assert _png_dimensions(png) == (1024, _AUTO_CONTENT_HEIGHT)
    last = fake_engine.requests[-1]
    assert last["params"].get("viewport") == "1024xauto", last["params"]


async def test_legacy_full_page_retry_surfaces_warning_through_mcp(
    screenshot_mcp_client: Client,
    fake_engine: _FakeEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ha_mcp.dashboard_screenshot import capture
    from ha_mcp.dashboard_screenshot.provision import EngineTarget

    async def resolve_legacy_puppet(_client: object) -> EngineTarget:
        return EngineTarget(
            url=fake_engine.url,
            engine_kind="puppet",
            engine_version="2.4.9",
        )

    monkeypatch.setattr(capture, "resolve_engine", resolve_legacy_puppet)
    request_count = len(fake_engine.requests)
    result = await screenshot_mcp_client.call_tool(
        "ha_get_dashboard_screenshot",
        {
            "dashboard_path": "lovelace/0",
            "width": 900,
            "full_page": True,
            "language": "e2e-legacy",
        },
    )

    payload = _parse_payload(result)
    images = _image_blocks(result)
    assert len(images) == 1
    assert [
        request["params"]["viewport"]
        for request in fake_engine.requests[request_count:]
    ] == ["900xauto", "900x4096"]
    assert payload["screenshots"][0]["viewport"]["height"] == 4096
    assert (
        payload["screenshots"][0]["local_capture_options"]["legacy_full_page_fallback"]
        is True
    )
    assert any("4096" in warning for warning in payload["warnings"])


async def test_get_dashboard_include_screenshot(
    screenshot_mcp_client: Client,
) -> None:
    """ha_config_get_dashboard(include_screenshot=True) returns config + PNG.

    Creates a storage-mode dashboard first: the auto-generated ``default``
    dashboard has no stored Lovelace config, so retrieving it raises
    "No config found" before screenshots are even reached.
    """
    url_path = "screenshot-sidecar-get-e2e"
    config = {
        "views": [
            {
                "title": "Sidecar Get E2E",
                "path": "overview",
                "cards": [{"type": "markdown", "content": "# Sidecar Get E2E"}],
            }
        ]
    }
    try:
        setup = _parse_payload(
            await screenshot_mcp_client.call_tool(
                "ha_config_set_dashboard",
                {"url_path": url_path, "config": config, "title": "Sidecar Get E2E"},
            )
        )
        assert setup.get("success"), f"dashboard create failed: {setup}"

        result = await screenshot_mcp_client.call_tool(
            "ha_config_get_dashboard",
            {"url_path": url_path, "include_screenshot": True},
        )
        payload = _parse_payload(result)
        assert payload.get("success"), f"get_dashboard failed: {payload}"
        assert payload["render_paths"][0]["url_path"] == url_path
        assert payload["render_paths"][0]["view_path"] == "overview"
        png = _extract_png_bytes(result)
        assert png is not None, (
            f"include_screenshot=True returned no image (warnings: {payload.get('warnings')})"
        )
        _png_dimensions(png)
    finally:
        await safe_call_tool(
            screenshot_mcp_client, "ha_config_delete_dashboard", {"url_path": url_path}
        )


async def test_set_dashboard_return_screenshot(
    screenshot_mcp_client: Client,
) -> None:
    """ha_config_set_dashboard(return_screenshot=True) returns result + PNG."""
    url_path = "screenshot-sidecar-e2e"
    config = {
        "views": [
            {
                "title": "Sidecar E2E",
                "path": "overview",
                "cards": [{"type": "markdown", "content": "# Sidecar E2E"}],
            }
        ]
    }
    try:
        result = await screenshot_mcp_client.call_tool(
            "ha_config_set_dashboard",
            {
                "url_path": url_path,
                "config": config,
                "title": "Sidecar E2E",
                "return_screenshot": True,
            },
        )
        payload = _parse_payload(result)
        assert payload.get("success"), f"set_dashboard failed: {payload}"
        assert payload["render_paths"][0]["url_path"] == url_path
        assert payload["render_paths"][0]["view_path"] == "overview"
        png = _extract_png_bytes(result)
        assert png is not None, (
            f"return_screenshot=True returned no image (warnings: {payload.get('warnings')})"
        )
        _png_dimensions(png)
    finally:
        await safe_call_tool(
            screenshot_mcp_client, "ha_config_delete_dashboard", {"url_path": url_path}
        )
