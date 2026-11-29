"""Manual Local stdio diagnostics."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.src.unit._astro_setup_wizard import (
    _build_wizard_dom,
    _click,
    _section_has_hidden_class,
)
from tests.src.unit._js_harness import _assert_clean_init, run_script
from tests.src.unit.test_astro_setup_js_behavior import YAML_DIALECTS as YAML_DIALECTS
from tests.src.unit.test_astro_setup_js_behavior import setup_script as setup_script
from tests.src.unit.test_astro_setup_js_behavior import wizard_vars as wizard_vars


class TestWizardStateMachine:
    def test_stdio_flow_skips_scope_and_reaches_config(
        self, setup_script: str, wizard_vars: dict[str, Any]
    ) -> None:
        """stdio-local forces scope=local and has no scope step:
        stdio-local -> claude-desktop -> macos reaches config while
        section-scope stays hidden the whole time."""
        result = run_script(
            setup_script,
            initial_html=_build_wizard_dom(wizard_vars),
            invoke=(
                _click("server-method", "stdio-local")
                + _click("client", "claude-desktop")
                + _click("platform", "macos")
            ),
        )
        _assert_clean_init(result)
        assert _section_has_hidden_class(result.dom, "section-scope"), (
            "section-scope must stay hidden for the stdio-local flow "
            "(scope is forced to 'local')"
        )
        assert not _section_has_hidden_class(result.dom, "section-config"), (
            "section-config should be visible after stdio-local + platform"
        )


class TestYamlDialects:
    @pytest.mark.parametrize("stdio", [True], ids=["stdio"])
    @pytest.mark.parametrize(
        "client_id", sorted(YAML_DIALECTS), ids=sorted(YAML_DIALECTS)
    )
    def test_yaml_client_gets_its_own_schema(
        self,
        client_id: str,
        stdio: bool,
        setup_script: str,
        wizard_vars: dict[str, Any],
    ) -> None:
        clients = {c["id"]: c for c in wizard_vars["clientsData"]}
        assert clients[client_id]["configFormat"] == "yaml", (
            f"test premise: {client_id!r} must be a YAML-config client"
        )
        own_marker, foreign_marker = YAML_DIALECTS[client_id]

        # stdio-local always asks for the platform; an HTTP method serving a
        # client with native HTTP support reaches config after scope alone.
        flow = (
            _click("server-method", "stdio-local")
            + _click("client", client_id)
            + _click("platform", "macos")
            if stdio
            else _click("server-method", "ha-addon")
            + _click("client", client_id)
            + _click("scope", "local")
        )
        result = run_script(
            setup_script,
            initial_html=_build_wizard_dom(wizard_vars),
            invoke=(
                flow + "document.body.dataset.configCode = "
                "document.querySelector('#config-output code').textContent || '';\n"
            ),
        )
        _assert_clean_init(result)
        match = re.search(r'data-config-code="([^"]*)"', result.dom)
        assert match is not None, "config-output was not captured"
        config = match.group(1)

        assert own_marker in config, (
            f"{client_id} ({'stdio' if stdio else 'http'}): emitted config is "
            f"missing its own root key {own_marker!r}; config={config!r}"
        )
        assert foreign_marker not in config, (
            f"{client_id} ({'stdio' if stdio else 'http'}): emitted config "
            f"carries {foreign_marker!r}, which belongs to the other YAML "
            f"client — the branch fell through to the wrong schema; "
            f"config={config!r}"
        )


class TestTileDisableGuards:
    def test_stdio_local_disables_transportless_client(
        self, setup_script: str, wizard_vars: dict[str, Any]
    ) -> None:
        # ChatGPT has no stdio transport (sse/streamable-http only); the local
        # stdio server can't serve it, so its client tile is disabled.
        result = run_script(
            setup_script,
            initial_html=_build_wizard_dom(wizard_vars),
            invoke=(
                _click("server-method", "stdio-local")
                + "document.body.dataset.chatgptDisabled = String("
                "document.querySelector('[data-client=\"chatgpt\"]').disabled);\n"
            ),
        )
        _assert_clean_init(result)
        assert 'data-chatgpt-disabled="true"' in result.dom
