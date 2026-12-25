"""The in-process server's worker thread, started for real (#1527, #1890, #1904).

Each test starts ``EmbeddedServerManager`` on a real ``hass`` with a real
administrator token: the worker imports the real ha-mcp, builds the real
server and serves it with the real uvicorn on a free loopback port. What a
test needs from a broken ha-mcp it gets from ``ImportHook``, which acts on the
worker's first import of a module.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import socket
import tempfile
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from homeassistant.components.http import ApiConfig
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import embedded_server as es
from custom_components.ha_mcp_tools.bundled_server import server_module
from custom_components.ha_mcp_tools.const import (
    DATA_ADMIN_TOKEN,
    DATA_SECRET_PATH,
    OPT_ENABLE_LLM_API,
    OPT_SERVER_PORT,
    OPT_SERVER_URL,
    SERVER_CONFIG_SUBDIR,
)

from .._embedded_server_core import (
    ImportHook,
    http_get,
    new_manager,
    running_server,
    server_options,
)
from .._embedded_server_core import embedded_server_env as embedded_server_env
from .._embedded_server_core import import_hook as import_hook

pytestmark = [
    pytest.mark.usefixtures("embedded_server_env", "socket_enabled"),
    pytest.mark.loop_debug,
]

HA_URL = "http://ha.local:8123"


async def refuses(port: int) -> bool:
    try:
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except ConnectionRefusedError:
        return True
    writer.close()
    return False


# -- start and stop ----------------------------------------------------------


async def test_a_started_server_listens_until_it_is_stopped(
    hass: HomeAssistant,
) -> None:
    async with running_server(hass) as (mgr, _entry):
        assert mgr.is_running
        assert not await refuses(mgr.port)

    assert not mgr.is_running
    assert await refuses(mgr.port)


async def test_a_shared_package_updated_on_disk_under_core_still_serves(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another integration's install moved idna on disk under a running Core:
    the server must still start, without asking for another restart."""
    import idna

    # The reported versions; Core's idna module keeps the one it loaded.
    loaded, installed = "3.21", "3.22"
    monkeypatch.setattr(idna, "__version__", loaded, raising=False)
    dist_info = tmp_path / f"idna-{installed}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: idna\nVersion: {installed}\n"
    )
    (dist_info / "RECORD").write_text("idna/__init__.py,,\n")
    (tmp_path / "idna").mkdir()
    (tmp_path / "idna" / "__init__.py").touch()
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(idna, "__file__", str(tmp_path / "idna" / "__init__.py"))

    async with running_server(hass) as (mgr, _entry):
        assert mgr.is_running
        assert not await refuses(mgr.port)


async def test_stopping_a_server_that_never_started_is_a_noop(
    hass: HomeAssistant,
) -> None:
    mgr, _entry = await new_manager(hass)

    await mgr.async_stop()

    assert not mgr.is_running


async def test_a_browser_that_opens_the_server_url_sees_the_setup_guidance(
    hass: HomeAssistant,
) -> None:
    async with running_server(hass) as (mgr, entry):
        status, body = await http_get(mgr.port, entry.data[DATA_SECRET_PATH])

    assert status == 405
    assert "HA-MCP server is up and running" in body


async def test_a_busy_port_stops_the_start_naming_the_cause(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """uvicorn turns a bind failure into ``SystemExit``; without unwrapping it the
    start only reported a readiness timeout (#1904)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        options = {**server_options(), OPT_SERVER_PORT: taken.getsockname()[1]}
        mgr, _entry = await new_manager(hass, token=True, options=options)

        with pytest.raises(es.EmbeddedServerError) as err:
            await mgr.async_start()
        await mgr.async_stop()

    assert err.value.kind == "start"
    assert "exited during startup" in str(err.value)
    assert os.strerror(errno.EADDRINUSE).lower() in str(err.value).lower()
    assert "failed to start" not in str(err.value)


# -- what the worker is handed -----------------------------------------------


async def test_the_worker_sees_its_config_dir_and_no_secret_in_the_environment(
    hass: HomeAssistant,
) -> None:
    """The loopback URL and the token reach ha-mcp in memory, never ``os.environ``."""
    async with running_server(hass) as (_mgr, entry):
        token = entry.data[DATA_ADMIN_TOKEN]
        config_dir = os.environ["HA_MCP_CONFIG_DIR"]

        assert config_dir == hass.config.path(SERVER_CONFIG_SUBDIR)
        assert await hass.async_add_executor_job(os.path.isdir, config_dir)
        assert os.environ["HA_MCP_EMBEDDED"] == "1"
        assert "HOMEASSISTANT_URL" not in os.environ
        assert "HOMEASSISTANT_TOKEN" not in os.environ
        assert token not in os.environ.values()


async def test_the_servers_settings_warnings_carry_the_integrations_name(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The integration's debug switch and log filter go by that name."""
    settings = Path(hass.config.path(SERVER_CONFIG_SUBDIR))
    await hass.async_add_executor_job(settings.mkdir)
    broken = [settings / "feature_flags.json", settings / "backup_settings.json"]
    for file in broken:
        file.write_text("not json")

    async with running_server(hass):
        pass

    for file in broken:
        loggers = {r.name for r in caplog.records if str(file) in r.getMessage()}
        assert loggers
        for name in loggers:
            assert name.startswith("custom_components.ha_mcp_tools.")


async def test_a_reload_returns_to_a_config_dir_that_can_be_written_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The server remembers the directory it falls back to."""
    config_dir = hass.config.path(SERVER_CONFIG_SUBDIR)
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    real = tempfile.mkstemp

    def read_only(*args: Any, **kwargs: Any) -> tuple[int, str]:
        if str(kwargs.get("dir")) == config_dir:
            raise OSError(errno.EROFS, os.strerror(errno.EROFS))
        return real(*args, **kwargs)

    monkeypatch.setattr(tempfile, "tempdir", str(fallback))
    monkeypatch.setattr(tempfile, "mkstemp", read_only)

    async with running_server(hass) as (manager, _entry):
        get_data_dir = server_module("utils.data_paths").get_data_dir
        assert get_data_dir() == fallback / "ha-mcp"

        await manager.async_stop()
        monkeypatch.setattr(tempfile, "mkstemp", real)
        await manager.async_start()

        assert get_data_dir() == Path(config_dir)


async def test_the_worker_is_handed_the_connection_in_memory(
    hass: HomeAssistant,
) -> None:
    options = {OPT_SERVER_URL: f"{HA_URL}/"}  # a trailing slash is trimmed
    async with running_server(hass, options=options) as (_mgr, entry):
        config = server_module("config")
        settings = config.get_global_settings()

        assert settings.homeassistant_url == HA_URL
        assert settings.homeassistant_token == entry.data[DATA_ADMIN_TOKEN]
        # Home Assistant's own directory, so blueprints can be read directly (#2329).
        assert config.get_embedded_config_dir() == hass.config.config_dir
        assert config.should_emit_llm_api_metadata() is True


async def test_the_llm_api_option_reaches_the_server(hass: HomeAssistant) -> None:
    async with running_server(hass, options={OPT_ENABLE_LLM_API: False}):
        assert server_module("config").should_emit_llm_api_metadata() is False


@pytest.mark.parametrize(
    ("api", "options", "url", "verify_ssl"),
    [
        (
            ApiConfig("127.0.0.1", "127.0.0.1", 8443, True),
            {},
            "https://127.0.0.1:8443",
            False,
        ),
        (
            ApiConfig("127.0.0.1", "127.0.0.1", 8443, True),
            {OPT_SERVER_URL: f"{HA_URL}/"},
            HA_URL,
            True,
        ),
        (
            ApiConfig("127.0.0.1", "127.0.0.1", 8123, True),
            {OPT_SERVER_URL: "http://127.0.0.1:8123"},
            "https://127.0.0.1:8123",
            False,
        ),
    ],
    ids=["derived from ssl", "explicit override wins", "stored default is no override"],
)
async def test_the_loopback_url_follows_the_http_integrations_port_and_tls(
    hass: HomeAssistant,
    api: ApiConfig,
    options: dict[str, Any],
    url: str,
    verify_ssl: bool,
) -> None:
    """Issue #1890: plaintext into a TLS socket killed every Home Assistant round
    trip while the MCP handshake kept working; the certificate is issued for the
    hostname, never for 127.0.0.1, so verification on that hop is off."""
    hass.config.api = api
    async with running_server(hass, options=options):
        settings = server_module("config").get_global_settings()

        assert settings.homeassistant_url == url
        assert settings.verify_ssl is verify_ssl


async def test_the_cached_settings_are_reset_before_the_connection_is_registered(
    hass: HomeAssistant, import_hook: ImportHook
) -> None:
    """A reload keeps ha-mcp imported, so settings built on the first start would
    serve stale feature flags to every later start."""
    order: list[str] = []

    def record(config: Any) -> None:
        reset, register = config.reset_global_settings, config.set_embedded_connection

        def reset_recorded() -> None:
            order.append("reset")
            reset()

        def register_recorded(*args: Any, **kwargs: Any) -> None:
            order.append("register")
            register(*args, **kwargs)

        config.reset_global_settings = reset_recorded
        config.set_embedded_connection = register_recorded

    import_hook.after("ha_mcp.config", record)
    async with running_server(hass):
        pass

    assert order == ["reset", "register"]


async def test_a_server_that_did_not_take_the_connection_refuses_to_serve(
    hass: HomeAssistant, import_hook: ImportHook
) -> None:
    """A sentinel connection would fail every tool call while the start looked fine."""

    def ignore_connection(config: Any) -> None:
        config.set_embedded_connection = lambda *args, **kwargs: None

    import_hook.after("ha_mcp.config", ignore_connection)
    mgr, _entry = await new_manager(hass, token=True, options=server_options())

    with pytest.raises(es.EmbeddedServerError) as err:
        await mgr.async_start()
    await mgr.async_stop()

    assert "sentinel" in str(err.value).lower()
    assert await refuses(mgr.port)


async def test_private_sdk_log_level_follows_core_until_saved_in_settings_ui(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    def effective_levels() -> list[int]:
        return [
            server_module(module).logger.getEffectiveLevel()
            for module in (
                "_vendor.fastmcp.server.server",
                "_vendor.mcp.server.streamable_http",
                "_vendor.mcp.server.streamable_http_manager",
            )
        ]

    async with running_server(hass) as (mgr, entry):
        for fastmcp_level, integration_level in (
            (logging.WARNING, logging.ERROR),
            (logging.ERROR, logging.WARNING),
        ):
            caplog.set_level(fastmcp_level, logger="fastmcp")
            caplog.set_level(integration_level, logger="custom_components.ha_mcp_tools")
            assert effective_levels() == [
                fastmcp_level,
                integration_level,
                integration_level,
            ]
        path = entry.data[DATA_SECRET_PATH] + "/api/settings/advanced"
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"http://127.0.0.1:{mgr.port}{path}", json={"log_level": "DEBUG"}
            ) as response,
        ):
            assert response.status == 200
            assert (await response.json())["restart_required"]

    async with running_server(hass):
        assert effective_levels() == [logging.DEBUG] * 3
    assert effective_levels() == [logging.ERROR, logging.WARNING, logging.WARNING]


async def test_the_sdk_log_filters_are_installed(
    hass: HomeAssistant, import_hook: ImportHook
) -> None:
    installed: list[bool] = []

    def record(module: Any) -> None:
        real = module.install_sdk_log_filters

        def install_recorded() -> None:
            installed.append(True)
            real()

        module.install_sdk_log_filters = install_recorded

    import_hook.after("ha_mcp.log_filters", record)
    async with running_server(hass):
        pass

    assert installed == [True]


async def test_a_failing_log_filter_install_never_blocks_a_start(
    hass: HomeAssistant, import_hook: ImportHook, caplog: pytest.LogCaptureFixture
) -> None:
    """The filters only quieten the log; the server is worth more than they are."""
    caplog.set_level(logging.WARNING, logger=es.__name__)

    def broken(module: Any) -> None:
        def install() -> None:
            raise RuntimeError("filters broke")

        module.install_sdk_log_filters = install

    import_hook.after("ha_mcp.log_filters", broken)
    async with running_server(hass) as (mgr, _entry):
        assert mgr.is_running

    assert "log-noise filters" in caplog.text
    assert "filters broke" in caplog.text


# -- a worker that fails to import --------------------------------------------


async def test_a_worker_crash_surfaces_as_a_start_error(
    hass: HomeAssistant, import_hook: ImportHook
) -> None:
    import_hook.fail("ha_mcp.server", RuntimeError("serve failed"))
    mgr, _entry = await new_manager(hass, token=True, options=server_options())

    with pytest.raises(es.EmbeddedServerError, match="worker thread crashed") as err:
        await mgr.async_start()
    await mgr.async_stop()

    assert err.value.kind == "start"
    assert "serve failed" in str(err.value)
    assert not mgr.is_running


@pytest.mark.parametrize(
    ("missing", "kind"),
    [
        # One of the component's own files: redownload it.
        ("custom_components.ha_mcp_tools._bundled.ha_mcp._vendor.fastmcp", "package"),
        # A package Home Assistant supplies: redownloading cannot bring it back.
        ("pydantic_core", "dependency"),
    ],
)
async def test_an_import_failure_names_whose_package_is_missing(
    hass: HomeAssistant, import_hook: ImportHook, missing: str, kind: str
) -> None:
    import_hook.fail(
        "ha_mcp.server",
        ModuleNotFoundError(f"No module named {missing!r}", name=missing),
    )
    mgr, _entry = await new_manager(hass, token=True, options=server_options())

    with pytest.raises(es.EmbeddedServerError) as err:
        await mgr.async_start()
    await mgr.async_stop()

    assert err.value.kind == kind
    assert missing in str(err.value)
