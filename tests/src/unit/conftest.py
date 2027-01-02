"""Unit-test environment: no developer state, no side processes.

The one exception is the JS harness worker, started for JSDOM modules (see
``_js_harness_started_before_tests``).

See ``pytest_configure`` for collection and ``_unit_test_env`` for the
variables every unit test starts with.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
from collections.abc import Iterator
from importlib.metadata import version
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.typing import WebSocketGenerator

from tests.test_constants import core_to_test

if TYPE_CHECKING:
    from ha_mcp.client.rest_client import HomeAssistantClient

# Core's own test plugin: the ``hass`` fixture, ``MockConfigEntry`` and its
# socket/thread/task checks. pyproject.toml blocks its entry point so the E2E
# tree never loads it. Nothing above imports Home Assistant: the plugin patches
# Core's JSON and time helpers before Core is first imported.
# ``_core_client`` holds the native client fixtures shared by the unit tests.
pytest_plugins = [
    "pytest_homeassistant.plugins",
    "tests.core_stand_in_guard",
    "tests.executor_job_guard",
    "tests.logger_registry_snapshot",
    "tests.release_finished_core",
    "tests.stale_bundle_guard",
    "tests.sys_path_dedupe",
    "tests.src.unit._core_client",
    "tests.src.unit._settings_script",
]

# quickjs starts its shared worker thread on import; importing it here starts
# that thread before any test, so Core's leftover-thread check never sees it.
importlib.import_module("quickjs")


_ISOLATION_VARS = ("HA_MCP_CONFIG_DIR", "HA_MCP_DISABLE_SETTINGS_UI")
# Set on import, not in ``pytest_configure``: pytest imports the conftest of a
# directory named on the command line before that hook runs, and such a
# conftest can import ``ha_mcp``, whose modules read settings at import time;
# this conftest, their parent, is imported first. The variables are restored
# once collection finishes, so tests from other trees in the same session run
# with the environment they expect; ``_unit_test_env`` sets them again for
# each unit test.
_SESSION_DATA_DIR = tempfile.mkdtemp(prefix="ha-mcp-unit-")
_PREVIOUS_ENV: dict[str, str | None] = {
    name: os.environ.get(name) for name in _ISOLATION_VARS
}
os.environ["HA_MCP_CONFIG_DIR"] = _SESSION_DATA_DIR
os.environ["HA_MCP_DISABLE_SETTINGS_UI"] = "1"


def pytest_configure(config: pytest.Config) -> None:
    installed = version("homeassistant")
    # Test modules would fail on names that an older Core does not have. The E2E
    # session's recorder seed (RECORDER_SEED_OUT) needs none: its environment
    # holds the pinned Core.
    writes_seed = "RECORDER_SEED_OUT" in os.environ
    if not writes_seed and (needed := core_to_test(installed)) != installed:
        raise pytest.UsageError(
            f"The installed Core {installed} is too old: the tests need {needed}. "
            "Run `uv run --no-sync python scripts/install_test_core.py`, then set "
            "UV_NO_SYNC=1 (docs/agents/development.md, Test commands)."
        )
    # Core's test plugin turns DEBUG on for a verbose run only, so a quiet and
    # a verbose run would log at different levels. INFO for both: pytest keeps
    # every test's captured log until the run ends, and a test that reads a
    # DEBUG record asks for it with ``caplog``, which Core's plugin sets to
    # DEBUG.
    logging.getLogger().setLevel(logging.INFO)


def pytest_collection_finish(session: pytest.Session) -> None:
    for name, value in _PREVIOUS_ENV.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Keep this runner's share of the suite (``UNIT_TEST_SHARD``, set in CI)."""
    shard = os.environ.get("UNIT_TEST_SHARD")
    if not shard:
        return
    from ._shards import in_shard

    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        (kept if in_shard(item.nodeid, shard) else dropped).append(item)
    config.hook.pytest_deselected(items=dropped)
    items[:] = kept


def pytest_unconfigure(config: pytest.Config) -> None:
    if _SESSION_DATA_DIR:
        shutil.rmtree(_SESSION_DATA_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def _unit_test_env(monkeypatch):
    """Set the environment every unit test starts from.

    - An empty ``HA_MCP_CONFIG_DIR`` per test. Without it, tests write tool
      config, usage logs or OAuth clients to the developer's ``~/.ha-mcp`` and
      see each other's files.
    - ``HA_MCP_DISABLE_SETTINGS_UI=1``: a test that runs ``main()`` for real
      would otherwise spawn a sidecar that outlives the run.
    - ``ENABLE_AUTO_BACKUP=false``: tool tests use ``MagicMock`` clients, and
      the ``@with_auto_backup`` pre-write hook fails on their ``base_url``.
    - ``HA_MCP_DISABLE_UPDATE_CHECK=1``: the status tools would otherwise call
      pypi.org.
    - ``LEGACY_COMPONENT_FALLBACK=false``: only the ``legacy_component_fallback``
      marker turns the setting on, whatever the developer's shell exports.
    - No inherited ``GIT_*`` variables, and no global or system git config:
      lefthook runs the suite inside a git hook, whose variables would make
      git in ``tmp_path`` act on the contributor's repository (#2907), and a
      global ``commit.gpgsign`` or ``tag.gpgsign`` would break the tests'
      commits and tags. Details: *Git isolation* in ``tests/AGENTS.md``.

    The cached ``Settings`` is reset too, since it holds the values read for
    the previous test, and so is what an entry point a test ran left behind. ``monkeypatch`` restores all of it after each test, so
    tests from other trees in the same session keep their own environment.
    A test that needs another value sets it with ``monkeypatch``.
    """
    # Not ``tmp_path_factory.mktemp``: pytest numbers a directory by listing
    # every one it made so far, which gets slower with each test of the suite.
    monkeypatch.setenv("HA_MCP_CONFIG_DIR", tempfile.mkdtemp(dir=_SESSION_DATA_DIR))
    monkeypatch.setenv("HA_MCP_DISABLE_SETTINGS_UI", "1")
    monkeypatch.setenv("ENABLE_AUTO_BACKUP", "false")
    monkeypatch.setenv("HA_MCP_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("LEGACY_COMPONENT_FALLBACK", "false")
    for name in [var for var in os.environ if var.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    from ha_mcp.config import reset_global_settings
    from ha_mcp.utils.data_paths import get_data_dir

    get_data_dir.cache_clear()
    reset_global_settings()
    yield
    get_data_dir.cache_clear()
    reset_global_settings()
    # The component's bundled copy remembers its own data directory.
    bundled = "custom_components.ha_mcp_tools._bundled.ha_mcp.utils.data_paths"
    if (data_paths := sys.modules.get(bundled)) is not None:
        data_paths.get_data_dir.cache_clear()
    # A test that ran an entry point leaves its server and settings mount behind.
    # Only the modules loaded now: a test may still have stand-ins in their place.
    for module, reset in (
        ("ha_mcp.__main__", "reset_main_runtime"),
        ("ha_mcp.settings_ui", "reset_http_settings_state"),
    ):
        clear = getattr(sys.modules.get(module), reset, None)
        if clear is not None:
            clear()
    # A server whose search transform failed marks search unavailable for the
    # whole process; the next test on this worker must not inherit that.
    if (tool_catalog := sys.modules.get("ha_mcp.tool_catalog")) is not None:
        tool_catalog.set_search_available(True)


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Core writes into its config directory; a shared one holds other tests' files."""
    return hass_tmp_config_dir


def _uses_js_harness(module: object) -> bool:
    from . import _js_harness

    return any(
        getattr(value, "__module__", None) == _js_harness.__name__
        for value in vars(module).values()
    )


@pytest.fixture(autouse=True, scope="module")
def _js_harness_started_before_tests(request: pytest.FixtureRequest) -> None:
    """Start the JS harness's node worker before a JSDOM test module runs.

    The worker and its two pipe-reader threads live for the whole process
    (see ``_js_harness``). Core's plugin fails a test that ends with a thread it
    did not start with, so the worker starts here, ahead of every test.
    """
    if not _uses_js_harness(request.module):
        return
    from . import _js_harness

    try:
        _js_harness.skip_if_unsupported()
    except pytest.skip.Exception:
        return
    _js_harness.start_worker()


@pytest.fixture(autouse=True)
async def enable_event_loop_debug(request: pytest.FixtureRequest) -> None:
    """Replaces Core's fixture of the same name, which turns on asyncio debug
    mode for every test.

    In debug mode every scheduled callback and task records its stack, and
    each frame's source file is stat'ed: about a thousand stats per test,
    which dominates a test's time where file access is slow. Its one check
    our code needs is the error for a loop call from another thread, so a
    module whose code crosses threads opts in with ``loop_debug``.
    """
    if request.node.get_closest_marker("loop_debug"):
        asyncio.get_running_loop().set_debug(True)


@pytest.fixture(autouse=True)
def _no_threads_left_by_the_test(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Stop what a test started on its own, before Core's plugin checks threads.

    That is a replacement JS harness worker (when the test killed the shared
    one), quickjs engines created with ``own_executor`` (card definitions, whose
    cached build is dropped with them) and
    the usage-log writer. Stopping the writer also keeps the next test's usage
    log in its own config directory. AnyIO stops its worker threads when the
    test's task ends, but does not wait for them to exit; they are joined here.
    """
    from . import _js_harness

    worker = _js_harness.current_worker()
    threads_before = set(threading.enumerate())
    pools: list[concurrent.futures.ThreadPoolExecutor] = []

    pool_type = concurrent.futures.ThreadPoolExecutor
    original_init = pool_type.__init__

    def record_pool(
        pool: concurrent.futures.ThreadPoolExecutor, *args: Any, **kwargs: Any
    ) -> None:
        original_init(pool, *args, **kwargs)
        if str(kwargs.get("thread_name_prefix", "")).startswith("quickjs-worker"):
            pools.append(pool)

    monkeypatch.setattr(pool_type, "__init__", record_pool)
    try:
        yield
    finally:
        for pool in pools:
            pool.shutdown(wait=True)
        if pools:
            # A cached frontend build runs on the pool just shut down; the
            # next test builds its own.
            from custom_components.ha_mcp_tools import card_definitions

            card_definitions.reset_card_definitions_state()
        if _js_harness.current_worker() is not worker:
            _js_harness.stop_worker()
        from ha_mcp.utils.usage_logger import shutdown_usage_logger

        shutdown_usage_logger()
        for thread in set(threading.enumerate()) - threads_before:
            if thread.name == "AnyIO worker thread":
                thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _logging_put_back() -> Iterator[None]:
    """The CLI entry points (``main_oauth``, ``main_oidc``) reconfigure the root
    logger and set the ``ha_mcp`` and ``fastmcp`` levels process-wide; a later
    test on the same worker would lose its DEBUG records."""
    root = logging.getLogger()
    names = ("ha_mcp", "ha_mcp.auth", "ha_mcp.auth.provider", "fastmcp")
    levels = {name: logging.getLogger(name).level for name in names}
    root_level, root_handlers = root.level, root.handlers[:]
    yield
    # Only what a test changed: ``setLevel`` clears every logger's level cache.
    if root.level != root_level:
        root.setLevel(root_level)
    if root.handlers != root_handlers:
        root.handlers[:] = root_handlers
    for name, level in levels.items():
        if logging.getLogger(name).level != level:
            logging.getLogger(name).setLevel(level)


@pytest.fixture(autouse=True)
def _ssl_without_truststore_injection() -> None:
    """Undo the ``truststore.inject_into_ssl()`` that importing ``ha_mcp.__main__`` runs.

    The CLI injects truststore into ``ssl`` process-wide; the in-process server
    never imports ``__main__`` for exactly this reason. Core replaces
    truststore's context with a certifi one, and with both in place every new
    ``ssl.SSLContext`` recurses. Test modules import ``__main__`` during
    collection, so each test starts from the stock ``ssl`` module.
    """
    import truststore

    truststore.extract_from_ssl()


@pytest.fixture(autouse=True)
def _no_frontend_engine_kept_by_the_test() -> Iterator[None]:
    """Core's test plugin ends the threads a test started, the frontend
    engine's among them; no later test may use that dead engine."""
    yield
    if cards := sys.modules.get("custom_components.ha_mcp_tools.card_definitions"):
        cards.reset_card_definitions_state()


@pytest.fixture(autouse=True)
def _no_package_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Core reports a missing requirement as not installable. An install would
    replace packages in the environment every worker and subprocess imports
    from, and a process starting at that moment finds one missing."""
    monkeypatch.setattr(
        "homeassistant.util.package.install_package", lambda *_, **__: False
    )


@pytest.fixture(autouse=True)
def _clear_update_check_memo():
    """Clear ``get_update_info``'s in-memory ``lru_cache`` before each test.

    ``get_update_info`` memoizes its result process-wide (the check runs once per
    process, no disk). Without clearing, a result memoized by ``test_update_check``
    (which opts back into the check) would leak into unrelated tests in the same
    process. Cleared before each test so every test starts from a cold memo.
    """
    from ha_mcp.update_check import get_update_info

    get_update_info.cache_clear()
    yield


@pytest.fixture(autouse=True)
def _restore_fastmcp_host_origin_guard():
    """Restore fastmcp's Host/Origin guard env var + setting after each test.

    ``transport_security.ensure_host_origin_guard_default_off`` runs for real in
    server-creation paths some unit tests exercise (e.g. via ``create_server``)
    and writes ``os.environ`` and the fastmcp settings singleton directly, which
    ``monkeypatch`` cannot revert. Snapshot and restore both so those mutations do
    not leak across tests once fastmcp exposes the guard (>= 3.4.3).
    """
    env_key = "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION"
    attr = "http_host_origin_protection"
    prev_env = os.environ.get(env_key)
    from ha_mcp._vendor import fastmcp

    settings = getattr(fastmcp, "settings", None)
    has_attr = settings is not None and hasattr(settings, attr)
    prev_setting = getattr(settings, attr) if has_attr else None
    yield
    if prev_env is None:
        os.environ.pop(env_key, None)
    else:
        os.environ[env_key] = prev_env
    if has_attr:
        setattr(settings, attr, prev_setting)


@pytest.fixture
def tool_search_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the search catalog on the main endpoint (``ENABLE_TOOL_SEARCH``)."""
    from ha_mcp.config import get_global_settings

    monkeypatch.setattr(get_global_settings(), "enable_tool_search", True)


@pytest.fixture(autouse=True)
def _no_opened_flows() -> Iterator[None]:
    """Every test starts and ends with no integration flow opened by this server."""
    from ha_mcp.tools.flow_steps_rest import reset_opened_flows

    reset_opened_flows()
    yield
    reset_opened_flows()


@pytest.fixture(autouse=True)
def _join_closed_connection_threads(verify_cleanup: None) -> Iterator[None]:
    """Join workers from connections closed by this test before Core checks them.

    websockets leaves its keepalive thread to exit. aiosqlite signals its
    close future from the worker just before breaking out of the worker loop.
    """
    before = set(threading.enumerate())
    yield
    for thread in set(threading.enumerate()) - before:
        if thread.name.endswith(("(keepalive)", "(_connection_worker_thread)")):
            thread.join(5)


class _NoComponentPathsTaken(logging.Handler):
    """Records each ``no_component_only`` path entered while the running
    Home Assistant serves the ``ha_mcp_tools`` commands."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.taken: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        from homeassistant.components import websocket_api
        from homeassistant.core import async_get_hass_or_none

        hass = async_get_hass_or_none()
        if (
            hass is not None
            and hass.is_running
            and "ha_mcp_tools/info" in hass.data.get(websocket_api.DOMAIN, {})
        ):
            self.taken.append(record.getMessage())

    def check(self) -> None:
        """Fail the test that left a path in the record."""
        if self.taken:
            pytest.fail(
                "Code for installs without the ha_mcp_tools component ran while "
                f"Home Assistant served it: {self.taken}. Fix the component path; "
                "only a test of the legacy_component_fallback setting may take them."
            )


@pytest.fixture
def no_component_guard() -> Iterator[_NoComponentPathsTaken]:
    """The record of the ``no_component_only`` paths a test took while Home
    Assistant served the component; any left in it fail the test."""
    # By name: importing the module here would import the tools for every test.
    log = logging.getLogger("ha_mcp.tools.no_component")
    handler = _NoComponentPathsTaken()
    level = log.level
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    handler.check()


@pytest.fixture
def no_component_paths(no_component_guard: _NoComponentPathsTaken) -> list[str]:
    """The paths in ``no_component_guard``'s record. Only the
    ``legacy_component_fallback`` marker (the setting on) lets an outdated or
    failing component take those paths.
    """
    return no_component_guard.taken


@pytest.fixture(autouse=True)
def _no_component_path_with_component(
    request: pytest.FixtureRequest, _unit_test_env: None
) -> Iterator[None]:
    """Watch for no-component paths, or, under the ``legacy_component_fallback``
    marker, turn that setting on for the test (after ``_unit_test_env`` turns
    it off)."""
    if not request.node.get_closest_marker("legacy_component_fallback"):
        request.getfixturevalue("no_component_paths")
        yield
        return
    from ha_mcp.config import reset_global_settings

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LEGACY_COMPONENT_FALLBACK", "true")
        reset_global_settings()
        yield
    # Settings are cached: read them again without the setting.
    reset_global_settings()


# Advice to get the component: it is named, and the text says to get it.
_NAMES_THE_COMPONENT = re.compile(
    r"ha_mcp_tools|HA-MCP (?:integration|component)|custom component", re.I
)
_SAYS_TO_GET_IT = re.compile(
    r"\b(?:install|update|upgrade)\b|older than this server", re.I
)


class _EmbeddedComponentAdvice:
    """Records each tool error built in the embedded server that tells the
    user to install or update the component the server ships inside."""

    def __init__(self) -> None:
        self.advised: list[str] = []

    def see(self, error_response: dict[str, Any]) -> None:
        from ha_mcp.config import is_embedded_mode

        if not is_embedded_mode():
            return
        error = error_response.get("error")
        if isinstance(error, dict):
            parts = [error.get(key) for key in ("message", "details", "suggestion")]
            parts += error.get("suggestions") or []
        else:
            parts = [error]
        text = " ".join(str(part) for part in parts if part)
        if _NAMES_THE_COMPONENT.search(text) and _SAYS_TO_GET_IT.search(text):
            self.advised.append(text)

    def check(self) -> None:
        """Fail the test that left an error in the record."""
        if self.advised:
            pytest.fail(
                "The embedded server ships inside the ha_mcp_tools component, yet "
                f"a tool error told the user to install or update it: {self.advised}. "
                "Say to report the failure instead (failed_component_remedies)."
            )


# The records of the running test; the session's watch feeds them.
_ADVICE_RECORDS: list[_EmbeddedComponentAdvice] = []


@pytest.fixture(scope="session")
def _tool_errors_watched() -> Iterator[None]:
    """Every structured tool error passes the running test's records on its
    way to being built. The module that defines the builder and every loaded
    module that imported it by name get the watch; a module imported later
    takes it from the defining module."""
    # Session fixtures run before _unit_test_env, and ha_mcp reads its settings
    # when first imported: import it with the isolation set.
    with pytest.MonkeyPatch.context() as env:
        env.setenv("HA_MCP_CONFIG_DIR", _SESSION_DATA_DIR)
        env.setenv("HA_MCP_DISABLE_SETTINGS_UI", "1")
        from ha_mcp.tools import helpers

    real = helpers.tool_error_from_response

    def watched(error_response: dict[str, Any]) -> Any:
        for record in _ADVICE_RECORDS:
            record.see(error_response)
        return real(error_response)

    with pytest.MonkeyPatch.context() as patch:
        for name, module in list(sys.modules.items()):
            if name.split(".")[0] != "ha_mcp" or not isinstance(module, ModuleType):
                continue
            if vars(module).get("tool_error_from_response") is real:
                patch.setattr(module, "tool_error_from_response", watched)
        yield


@pytest.fixture
def embedded_advice_guard(
    _tool_errors_watched: None,
) -> Iterator[_EmbeddedComponentAdvice]:
    """The record of the tool errors that told the user of the embedded server
    to install or update the component; any left in it fail the test."""
    record = _EmbeddedComponentAdvice()
    _ADVICE_RECORDS.append(record)
    try:
        yield record
    finally:
        _ADVICE_RECORDS.remove(record)
    record.check()


@pytest.fixture
def embedded_component_advice(
    embedded_advice_guard: _EmbeddedComponentAdvice,
) -> list[str]:
    """The error texts in ``embedded_advice_guard``'s record. Only a test of
    the guard builds such an error on purpose."""
    return embedded_advice_guard.advised


@pytest.fixture(autouse=True)
def _no_component_advice_in_embedded(embedded_component_advice: list[str]) -> None:
    """Watch every test for advice the embedded server cannot follow."""


@pytest.fixture
def embedded(core_client: HomeAssistantClient) -> Iterator[None]:
    """The server runs in-process, as the component's server entry starts it."""
    from ha_mcp import config

    config.set_embedded_connection(
        core_client.base_url, core_client.token, llm_api_enabled=True
    )
    try:
        yield
    finally:
        config.reset_embedded_connection()


@pytest.fixture
def redact_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the redact_secrets toggle on for one test."""
    monkeypatch.setattr(
        "ha_mcp.redaction.get_global_settings",
        lambda: SimpleNamespace(redact_secrets=True, redact_app_option_keys=""),
    )


@pytest.fixture
async def component_ws(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> Any:
    """A WebSocket client of a real ``hass`` with the ``ha_mcp_tools/*`` commands.

    The caller is an admin; ``component_ws_read_only`` is the same for a
    non-admin. Use ``await ws_call(client, "ha_mcp_tools/info")`` from
    ``_component_core`` to send one command and get its reply.
    """
    from custom_components.ha_mcp_tools import websocket_api

    websocket_api.async_register_commands(hass)
    return await hass_ws_client(hass)


@pytest.fixture
async def component_ws_read_only(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
) -> Any:
    """``component_ws`` for a user who is not an admin."""
    from custom_components.ha_mcp_tools import websocket_api

    websocket_api.async_register_commands(hass)
    return await hass_ws_client(hass, hass_read_only_access_token)
