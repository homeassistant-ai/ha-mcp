"""HTTP client configuration and scope selection in the setup wizard."""

from __future__ import annotations

import re
from typing import Any

import pytest

from ._astro_setup_wizard import (
    _build_wizard_dom,
    _click,
    bundle_setup_script,
    load_wizard_vars,
)
from ._js_harness import _assert_clean_init, run_script

_CAPTURE = """
document.body.dataset.configCode = (
  document.querySelector('#config-output code').textContent || ''
);
document.body.dataset.instructionsHtml = String(
  document.getElementById('setup-instructions').innerHTML || ''
);
"""


@pytest.fixture(scope="module")
def setup_script() -> str:
    return bundle_setup_script()


@pytest.fixture(scope="module")
def wizard_vars() -> dict[str, Any]:
    return load_wizard_vars()


def test_continue_http_config_is_a_standalone_block(
    setup_script: str, wizard_vars: dict[str, Any]
) -> None:
    """Continue's ``.continue/mcpServers/*.yaml`` files need the document
    metadata (``name``, ``version``, ``schema``); the stdio variant has it and
    the HTTP variant must too."""
    result = run_script(
        setup_script,
        initial_html=_build_wizard_dom(wizard_vars),
        invoke=(
            _click("server-method", "ha-addon")
            + _click("client", "continue")
            + _click("scope", "local")
            + _CAPTURE
        ),
    )
    _assert_clean_init(result)
    match = re.search(r'data-config-code="([^"]*)"', result.dom)
    assert match is not None, "config-output was not captured"
    config = match.group(1).replace("&quot;", '"').replace("&#10;", "\n")

    # name and version are free-form (so not pinned); schema v1 is Continue's.
    assert re.match(r"name: \S.*\nversion: \S+\nschema: v1\n", config), config


def test_scope_hover_leaving_restores_the_selected_diagram(
    setup_script: str, wizard_vars: dict[str, Any]
) -> None:
    """Hovering the other scope tile previews its diagram; moving away must
    bring the selected scope's diagram back instead of leaving the preview."""
    result = run_script(
        setup_script,
        initial_html=_build_wizard_dom(wizard_vars),
        invoke=(
            _click("server-method", "ha-addon")
            + _click("client", "cursor")
            + _click("scope", "local")
            + """
            const remote = document.querySelector('[data-scope="remote"]');
            remote.dispatchEvent(new window.MouseEvent('mouseenter'));
            document.body.dataset.hoverRemoteHidden = String(
              document.getElementById('arch-remote').classList.contains('hidden')
            );
            remote.dispatchEvent(new window.MouseEvent('mouseleave'));
            document.body.dataset.afterNetworkHidden = String(
              document.getElementById('arch-network').classList.contains('hidden')
            );
            document.body.dataset.afterRemoteHidden = String(
              document.getElementById('arch-remote').classList.contains('hidden')
            );
            """
        ),
    )
    _assert_clean_init(result)
    assert 'data-hover-remote-hidden="false"' in result.dom, (
        "hover should preview remote"
    )
    assert 'data-after-network-hidden="false"' in result.dom, (
        "selected diagram not restored"
    )
    assert 'data-after-remote-hidden="true"' in result.dom, (
        "preview diagram still shown"
    )
