"""HTTP client configuration and scope selection in the setup wizard."""

from __future__ import annotations

import html
import re
import shlex
from typing import Any

import pytest

from ._astro_setup_wizard import (
    CAPTURE_WIZARD_OUTPUT,
    SETUP_ASTRO,
    SITE,
    _build_wizard_dom,
    _click,
    _section_has_hidden_class,
)
from ._astro_setup_wizard import setup_script as setup_script
from ._astro_setup_wizard import wizard_vars as wizard_vars
from ._js_harness import _assert_clean_init, run_script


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
            + CAPTURE_WIZARD_OUTPUT
        ),
    )
    _assert_clean_init(result)
    match = re.search(r'data-config-code="([^"]*)"', result.dom)
    assert match is not None, "config-output was not captured"
    config = match.group(1).replace("&quot;", '"').replace("&#10;", "\n")

    # name and version are free-form (so not pinned); schema v1 is Continue's.
    assert re.match(r"name: \S.*\nversion: \S+\nschema: v1\n", config), config


def _start_command(instructions: str, program: str) -> list[str]:
    text = html.unescape(re.sub(r"<[^>]+>", "\n", instructions))
    lines = [
        line for line in text.splitlines() if line.strip().startswith(f"{program} ")
    ]
    assert len(lines) == 1, f"expected one {program} command: {text[:600]!r}"
    return shlex.split(lines[0])


@pytest.mark.parametrize(
    ("method", "platform"), [("docker", None), ("uvx", "linux"), ("uvx", "windows")]
)
def test_standalone_start_command_runs_the_http_server(
    setup_script: str,
    wizard_vars: dict[str, Any],
    method: str,
    platform: str | None,
) -> None:
    """The start command migrating Local stdio users copy must serve HTTP.

    The image's and the package's default command is the stdio server, which
    exits at once without a client on stdin. Docker must also keep the
    settings volume and pass the credentials into the container.
    """
    result = run_script(
        setup_script,
        initial_html=_build_wizard_dom(wizard_vars),
        invoke=(
            _click("server-method", method)
            + _click("client", "cursor")
            + _click("scope", "local")
            + (_click("platform", platform) if platform else "")
            + CAPTURE_WIZARD_OUTPUT
        ),
    )
    _assert_clean_init(result)
    match = re.search(r'data-instructions-html="([^"]*)"', result.dom)
    assert match is not None, "instructions were not captured"
    instructions = html.unescape(match.group(1))
    if method == "docker":
        *before, image, command = _start_command(instructions, "docker run")
        assert command == "ha-mcp-web"
        assert image.rsplit("/", 1)[-1].split(":")[0] == "ha-mcp"
        assert "ha-mcp-data:/home/mcpuser/.ha-mcp" in before
        for name in ("HOMEASSISTANT_URL", "HOMEASSISTANT_TOKEN"):
            assert any(arg.startswith(f"{name}=") for arg in before), name
    else:
        argv = _start_command(instructions, "uvx")
        package = argv[argv.index("--from") + 1]
        assert package.split("@")[0] == "ha-mcp"
        assert argv[-1] == "ha-mcp-web"


def test_method_in_the_url_selects_its_tile(
    setup_script: str, wizard_vars: dict[str, Any]
) -> None:
    """The README and the landing page link here with ``?method=ha-component``."""
    pages = (SITE.parents[1] / "README.md", SITE / "pages" / "index.astro")
    for page in pages:
        linked = re.findall(r"/setup/?\?method=([\w-]+)", page.read_text("utf-8"))
        assert set(linked) == {"ha-component"}, page.name
    assert 'data-server-method="ha-component"' in SETUP_ASTRO.read_text("utf-8")
    result = run_script(
        setup_script,
        initial_html=_build_wizard_dom(wizard_vars),
        prelude="window.history.replaceState({}, '', '?method=ha-component');",
    )
    _assert_clean_init(result)
    selected = re.findall(
        r'<button data-server-method="([^"]+)" class="selected"', result.dom
    )
    assert selected == ["ha-component"]
    assert not _section_has_hidden_class(result.dom, "section-client")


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


@pytest.mark.parametrize(
    "client_id, shown",
    [("claude-code", True), ("cursor", False)],
)
def test_claude_code_https_sign_in_note_only_on_its_webhook_url(
    client_id: str,
    shown: bool,
    setup_script: str,
    wizard_vars: dict[str, Any],
) -> None:
    """A Claude Code user copying the built-in webhook URL is told that
    ha_auth needs HTTPS on a LAN address (#3357); the note is Claude Code's
    own, so another client's instructions do not carry it."""
    result = run_script(
        setup_script,
        initial_html=_build_wizard_dom(wizard_vars),
        invoke=(
            _click("server-method", "ha-component")
            + _click("client", client_id)
            + _click("scope", "remote")
            + _click("remote-path", "builtin-webhook")
            + CAPTURE_WIZARD_OUTPUT
        ),
    )
    _assert_clean_init(result)
    match = re.search(r'data-instructions-html="([^"]*)"', result.dom)
    assert match is not None, "instructions were not captured"
    instructions = html.unescape(match.group(1))
    note = "Claude Code requires HTTPS for Home Assistant sign-in"
    assert (note in instructions) is shown
