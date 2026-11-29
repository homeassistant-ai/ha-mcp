"""Manual Local stdio diagnostics."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.src.unit._astro_setup_wizard import (
    _build_wizard_dom,
    _click,
)
from tests.src.unit._js_harness import _assert_clean_init, run_script
from tests.src.unit.test_astro_setup_wizard_platforms import _CAPTURE as _CAPTURE
from tests.src.unit.test_astro_setup_wizard_platforms import (
    setup_script as setup_script,
)
from tests.src.unit.test_astro_setup_wizard_platforms import wizard_vars as wizard_vars


def _stdio_output(
    setup_script: str, wizard_vars: dict[str, Any], client_id: str, platform: str
) -> tuple[str, str]:
    """``(config, instructions)`` after stdio-local -> client -> platform."""
    result = run_script(
        setup_script,
        initial_html=_build_wizard_dom(wizard_vars),
        invoke=(
            _click("server-method", "stdio-local")
            + _click("client", client_id)
            + _click("platform", platform)
            + _CAPTURE
        ),
    )
    _assert_clean_init(result)
    config = re.search(r'data-config-code="([^"]*)"', result.dom)
    instructions = re.search(r'data-instructions-html="([^"]*)"', result.dom)
    assert config is not None and instructions is not None, "output not captured"
    # Attribute round-trip: JSDOM serialises `"` as &quot; and newlines as &#10;.
    return (
        config.group(1).replace("&quot;", '"').replace("&#10;", "\n"),
        instructions.group(1),
    )


@pytest.mark.parametrize("client_id", ["codex", "gemini-cli", "claude-code"])
def test_docker_stdio_command_passes_credentials_into_the_container(
    client_id: str, setup_script: str, wizard_vars: dict[str, Any]
) -> None:
    """A ``docker run`` without ``-e`` starts a server that cannot reach Home
    Assistant: the image defaults both variables to empty strings, and an env
    set on the client side stays with the docker CLI process."""
    config, _ = _stdio_output(setup_script, wizard_vars, client_id, "docker")

    # Gemini CLI spells it `docker -- run ...`, so match the run flags, not "docker run".
    assert "run --rm -i" in config, config
    image = "ghcr.io/homeassistant-ai/ha-mcp:latest"
    assert image in config, config
    # Anything after the image is the container command, so both -e flags must precede it.
    for flag in (
        "-e HOMEASSISTANT_URL={{HOMEASSISTANT_URL}}",
        "-e HOMEASSISTANT_TOKEN={{HOMEASSISTANT_TOKEN}}",
    ):
        assert flag in config, config
        assert config.index(flag) < config.index(image), config


def test_copilot_cli_docker_stdio_steps_use_the_docker_command(
    setup_script: str, wizard_vars: dict[str, Any]
) -> None:
    """The Copilot CLI form steps are the config for that client, so with the
    Docker platform they must name the container command, not ``uvx``."""
    _, instructions = _stdio_output(setup_script, wizard_vars, "copilot-cli", "docker")

    assert "docker run --rm -i" in instructions, instructions[:600]
    assert "ha-mcp@latest" not in instructions, instructions[:600]


def test_docker_stdio_settings_hint_does_not_point_at_host_files(
    setup_script: str, wizard_vars: dict[str, Any]
) -> None:
    """The stdio sidecar binds 127.0.0.1 inside the container and writes
    ``ui.url`` into the volume, so the host-file instructions do not apply."""
    _, instructions = _stdio_output(setup_script, wizard_vars, "claude-code", "docker")

    assert "ui.url" not in instructions, instructions[-800:]
    assert "ha-mcp-data" in instructions, instructions[-800:]


@pytest.mark.parametrize("client_id", ["gemini-cli", "claude-code"])
@pytest.mark.parametrize(
    ("platform", "multiline"),
    [("macos", True), ("windows", False)],
    ids=["macos", "windows"],
)
def test_cli_commands_use_line_continuations_only_where_the_shell_has_them(
    client_id: str,
    platform: str,
    multiline: bool,
    setup_script: str,
    wizard_vars: dict[str, Any],
) -> None:
    """PowerShell treats a trailing backslash as text, so the Windows command
    is one line; POSIX shells keep the readable continuation form."""
    config, _ = _stdio_output(setup_script, wizard_vars, client_id, platform)

    assert ("\\\n" in config) is multiline, config
    assert "ha-mcp@latest" in config, config
