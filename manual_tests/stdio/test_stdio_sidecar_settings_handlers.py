"""Manual Local stdio diagnostics."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from ha_mcp.policy import persistence as policy_persistence
from ha_mcp.settings_ui import (
    SETTINGS_ROUTES,
    build_settings_handlers,
    dump_tool_metadata_cache,
    load_tool_metadata_cache,
)
from ha_mcp.utils import config_write_lock

from ._stdio_sidecar_core import data_dir as data_dir


def _app(key: str, path: str, *methods: str, **kwargs: Any) -> Starlette:
    handlers = build_settings_handlers(server=kwargs.pop("server", None), **kwargs)
    return Starlette(routes=[Route(path, handlers[key], methods=list(methods))])


def _recording_lock(events: list[str]) -> Any:
    @contextlib.contextmanager
    def lock(data_dir: Path | None = None) -> Iterator[None]:
        events.append("acquire")
        try:
            yield
        finally:
            events.append("release")

    return lock


class TestToolMetadataCache:
    def test_dump_and_load(self, data_dir: Path) -> None:
        payload = [{"name": "ha_get_state", "primary_tag": "Entity Operations"}]

        assert dump_tool_metadata_cache(payload) is True
        assert load_tool_metadata_cache() == payload

    def test_load_missing_file_returns_empty(self, data_dir: Path) -> None:
        assert load_tool_metadata_cache() == []

    def test_load_malformed_returns_empty(self, data_dir: Path) -> None:
        (data_dir / "tool_metadata.json").write_text("not json {{{")

        assert load_tool_metadata_cache() == []

    def test_load_wrong_shape_returns_empty(self, data_dir: Path) -> None:
        (data_dir / "tool_metadata.json").write_text('{"not": "a list"}')

        assert load_tool_metadata_cache() == []

    def test_a_dump_that_cannot_be_written_reports_false(self, data_dir: Path) -> None:
        """Stdio startup must not stop on cache I/O; the sidecar shows no tools."""
        (data_dir / "tool_metadata.json").mkdir()

        assert dump_tool_metadata_cache([{"name": "x"}]) is False

    def test_dump_is_atomic(
        self, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The dump overlaps the old, still-serving sidecar on every startup:
        a truncate-write would hand a concurrent Tools request an empty list."""
        cache = data_dir / "tool_metadata.json"
        cache.write_text('[{"name": "old"}]')
        at_replace: list[str] = []
        real_replace = os.replace

        def observing_replace(src: Any, dst: Any) -> None:
            at_replace.append(Path(dst).read_text())
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", observing_replace)

        assert dump_tool_metadata_cache([{"name": "new"}]) is True
        assert at_replace == ['[{"name": "old"}]']
        assert json.loads(cache.read_text()) == [{"name": "new"}]


class TestSidecarHandlers:
    def test_every_shared_route_has_a_handler(self) -> None:
        """The sidecar mounts SETTINGS_ROUTES from this handler set; the
        add-on root page is the only handler outside that table."""
        handlers = build_settings_handlers(server=None)

        routed = {key for _path, _methods, key in SETTINGS_ROUTES}
        assert set(handlers) == routed | {"root_page"}

    def test_tools_come_from_the_dumped_cache(self, data_dir: Path) -> None:
        payload = [{"name": "ha_call_event", "primary_tag": "System"}]
        dump_tool_metadata_cache(payload)
        app = _app("get_tools", "/api/settings/tools", "GET")

        resp = TestClient(app).get("/api/settings/tools")

        assert resp.status_code == 200
        assert resp.json()["tools"] == payload

    def test_policy_save_holds_the_cross_process_lock(
        self, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The sidecar is a separate process from the MCP server: without the
        policy tools' file lock (#2148) its version check is no compare-and-swap,
        and a save could overwrite a tool's commit."""
        events: list[str] = []
        real_save = policy_persistence.save_policy

        def recording_save(data_dir: Path, policy: Any) -> None:
            events.append("save")
            real_save(data_dir, policy)

        monkeypatch.setattr(
            config_write_lock, "config_file_lock", _recording_lock(events)
        )
        monkeypatch.setattr(policy_persistence, "save_policy", recording_save)
        app = _app("policy_put_config", "/api/policy/config", "PUT")

        resp = TestClient(app).put(
            "/api/policy/config",
            json={
                "wait_seconds": 60,
                "approval_ttl_minutes": 5,
                "rules": [],
                "version": 0,
            },
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["saved"] is True
        assert events == ["acquire", "save", "release"]

    def test_restart_is_refused_without_a_server(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even with SUPERVISOR_TOKEN inherited, the sidecar has no add-on to restart."""
        monkeypatch.setenv("SUPERVISOR_TOKEN", "x")
        app = _app("restart_addon", "/api/settings/restart", "POST")

        assert TestClient(app).post("/api/settings/restart").status_code == 400
