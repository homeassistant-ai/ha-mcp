"""Exercise the unpinned libraries shared between embedded HA-MCP and Core."""

import ssl
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path
from types import ModuleType

import certifi
import pytest
from homeassistant.util.httpx2_ssl import CertifiSSLContext
from pydantic import ValidationError
from typing_extensions import is_typeddict

from custom_components.ha_mcp_tools.bundled_server import (
    LoadedVersionMismatch,
    bundled_module,
    server_module,
    verify_shared_distribution,
)


def test_issue_report_identifies_the_private_websocket_client(monkeypatch):
    report = server_module("tools.tools_bug_report")
    monkeypatch.setitem(sys.modules, "ha_mcp", None)
    monkeypatch.setitem(sys.modules, "ha_mcp._vendor.websockets", None)

    state = report.websockets_dependency_state()

    assert state["vendored_import_ok"]
    assert state["vendored_version"] == server_module("_vendor.websockets").__version__
    assert state["vendored_c_speedups"] is False


def test_protocol_and_plugin_lookups_resolve_inside_the_bundle():
    uvicorn = bundled_module("uvicorn")
    context = bundled_module("opentelemetry.context")

    async def app(scope, receive, send):
        pass

    config = uvicorn.Config(app, ws="none", http="h11", log_config=None)
    config.load()
    lexer = bundled_module("pygments.lexers").get_lexer_by_name("python")
    style = bundled_module("pygments.styles").get_style_by_name("monokai")
    for implementation in (
        type(lexer),
        type(bundled_module("pygments.formatters").get_formatter_by_name("terminal")),
        style,
        config.http_protocol_class,
        config.lifespan_class,
        type(context.get_current()),
    ):
        assert implementation.__module__.startswith(
            "custom_components.ha_mcp_tools._bundled."
        )


def test_core_pydantic_builds_the_sdk_typed_dict():
    sdk = server_module("_vendor.mcp_types")
    assert is_typeddict(sdk.RequestParamsMeta)
    assert sdk.RequestParams.model_validate({"_meta": {"probe": 1}}).meta == {
        "probe": 1
    }


async def test_embedded_http_client_uses_cores_certificate_authorities(monkeypatch):
    module = server_module("client.rest_client")
    observed = []
    load = CertifiSSLContext.load_verify_locations

    def record(context, *args, **kwargs):
        load(context, *args, **kwargs)
        observed.append(set(context.get_ca_certs(binary_form=True)))

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(CertifiSSLContext, "load_verify_locations", record)
    client = module.HomeAssistantClient(
        base_url="https://localhost", token="offline-probe", verify_ssl=True
    )
    try:
        expected = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        expected.load_verify_locations(cafile=certifi.where())
        assert set(expected.get_ca_certs(binary_form=True)) in observed
    finally:
        await client.httpx_client.aclose()


def test_fastmcp_returns_a_native_custom_error_to_core_pydantic():
    transform = server_module("_vendor.fastmcp.tools.tool_transform")

    # This is the native object FastMCP hands to shared Pydantic after
    # translating an argument name. A second native module rejects its type.
    renamed = ValidationError.from_exception_data(
        "tool",
        [
            {
                "type": transform.PydanticCustomError("input", "invalid"),
                "loc": ("number",),
                "input": "bad",
            }
        ],
    )
    assert renamed.errors()[0]["loc"] == ("number",)


def test_core_http_client_alias_passes_but_a_reloaded_original_fails(monkeypatch):
    dist = distribution("httpx")
    verify_shared_distribution(dist)
    original = ModuleType("httpx")
    original.__file__ = str(dist.locate_file("httpx/__init__.py"))
    monkeypatch.setitem(sys.modules, "httpx", original)
    with pytest.raises(ImportError, match="httpx"):
        verify_shared_distribution(dist)


def test_an_unavailable_core_alias_probe_can_be_retried(tmp_path):
    """Start cold so an earlier audit's successful subprocess cannot mask a timeout."""
    probe = """
import asyncio, subprocess, sys
from importlib.metadata import distribution
from unittest.mock import patch
from pytest_homeassistant.common import MockConfigEntry, async_test_home_assistant
from custom_components.ha_mcp_tools.bundled_server import prepare_server, verify_shared_distribution
from custom_components.ha_mcp_tools.embedded_server import EmbeddedServerManager, EmbeddedServerError

async def check():
    async with async_test_home_assistant(config_dir=sys.argv[1]) as hass:
        prepare_server()
        manager = EmbeddedServerManager(hass, MockConfigEntry(domain="ha_mcp_tools"))
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("python", 30)) as run:
            try:
                await manager.async_check_dependency_conflicts()
            except EmbeddedServerError as err:
                assert err.kind == "start" and "aliases" in str(err), (err.kind, str(err))
            else:
                raise AssertionError("the audit completed without identifying Core's aliases")
            run.assert_called_once()
        await manager.async_check_dependency_conflicts()
        verify_shared_distribution(distribution("httpx"))

asyncio.run(check())
"""
    subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[3],
        check=True,
        timeout=300,
    )


def test_a_zero_padded_module_version_matches_its_normalized_metadata(
    monkeypatch, tmp_path
):
    """certifi 2026.7.22 calls itself ``2026.07.22``; that is not a stale import."""
    package = tmp_path / "padded"
    package.mkdir()
    (package / "__init__.py").write_text('__version__ = "2026.07.22"\n')
    info = tmp_path / "padded-2026.7.22.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: padded\nVersion: 2026.7.22\n"
    )
    (info / "RECORD").write_text("padded/__init__.py,,\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    module = __import__("padded")
    # Recorded as absent, so teardown removes it.
    del sys.modules["padded"]
    monkeypatch.setitem(sys.modules, "padded", module)
    dist = distribution("padded")

    verify_shared_distribution(dist)

    monkeypatch.setattr(module, "__version__", "2026.08.01")
    with pytest.raises(LoadedVersionMismatch, match=r"2026.08.01"):
        verify_shared_distribution(dist)
