"""The Local stdio deprecation banner on the settings page."""

from __future__ import annotations

import pytest

from ._js_harness import _assert_clean_init, run_script
from ._settings_ui_dom import DEFAULT_FETCHES, MIN_DOM


@pytest.mark.parametrize("deployment_mode", ["addon", "embedded", "pypi", "docker"])
def test_supported_installs_never_show_the_local_stdio_banner(
    settings_script: str, deployment_mode: str
) -> None:
    """The deprecation banner tells only Local stdio users to migrate.

    Shown on the app (add-on), the integration or a standalone server's page,
    it would tell users of a supported installation that theirs is deprecated.
    """
    from ha_mcp.settings_ui import render_settings_html

    assert '<div id="localStdioWarning" hidden>' in render_settings_html()
    fetches = {
        **DEFAULT_FETCHES,
        "/api/settings/info": {
            "status": 200,
            "json": {
                "is_addon": deployment_mode == "addon",
                "is_sidecar": False,
                "deployment_mode": deployment_mode,
                "instance_id": "test-id",
                "started_at": 0,
                "version": "8.2.0",
            },
        },
    }
    result = run_script(
        settings_script,
        initial_html=MIN_DOM,
        fetch_map=fetches,
        invoke=(
            "await new Promise(r => setTimeout(r, 200));"
            "document.body.dataset.stdioBanner = String("
            "!document.getElementById('localStdioWarning').hidden);"
        ),
    )
    _assert_clean_init(result)
    assert 'data-stdio-banner="false"' in result.dom
