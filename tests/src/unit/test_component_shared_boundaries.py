"""Exercise the unpinned libraries shared between embedded HA-MCP and Core."""

import ssl
import sys

import certifi
from homeassistant.util.httpx2_ssl import CertifiSSLContext
from pydantic import ValidationError
from typing_extensions import is_typeddict

from custom_components.ha_mcp_tools.bundled_server import (
    bundled_module,
    server_module,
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
