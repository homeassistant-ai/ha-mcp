"""The custom-paths editor on the settings page."""

from __future__ import annotations

import json

import pytest

from ._js_harness import run_script
from ._settings_ui_dom import DEFAULT_FETCHES, MIN_DOM

_EDITOR = (
    '<textarea id="fsCustomPathsInput">pyscript</textarea>'
    '<button id="fsCustomPathsSave"></button>'
    '<div id="fsCustomPathsStatus"></div>'
)


@pytest.mark.parametrize("status", [502, 200])
def test_save_names_the_status_of_a_proxy_error_page(
    status: int, settings_script: str
) -> None:
    """A proxy replaces the body of a 502, so there is no JSON to parse."""
    result = run_script(
        settings_script,
        initial_html=MIN_DOM + _EDITOR,
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/fs-custom-paths": {
                "status": status,
                "body": "<html>Bad gateway</html>",
            },
        },
        invoke="await saveFsCustomPaths();",
    )

    assert f"Save failed (HTTP {status})" in result.dom
    assert "SyntaxError" not in result.dom


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        ("await saveFsCustomPaths(); type();", "www\ntyped"),
        ("type(); await saveFsCustomPaths();", "www"),
    ],
    ids=["typed-after-save", "saved"],
)
def test_a_rerender_keeps_only_unsaved_paths(
    steps: str, expected: str, settings_script: str
) -> None:
    flags = {
        name: {"value": True, "origin": "default", "editable": True, "type": "bool"}
        for name in (
            "enable_beta_features",
            "enable_code_mode",
            "enable_filesystem_tools",
        )
    }
    result = run_script(
        settings_script,
        initial_html=MIN_DOM,
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/features": {
                "json": {
                    "flags": flags,
                    "beta_sub_flags": ["enable_code_mode", "enable_filesystem_tools"],
                }
            },
            "/api/settings/fs-custom-paths": {
                "json": {"success": True, "available": True, "paths": ["www"]}
            },
        },
        invoke=f"""
            await new Promise(r => setTimeout(r, 300));
            const editor = () => document.getElementById('fsCustomPathsInput');
            const type = () => {{
              editor().value = 'www\\ntyped';
              editor().dispatchEvent(new Event('input'));
            }};
            {steps}
            document.querySelector('[name="feature:enable_code_mode"]').click();
            console.log('editor', JSON.stringify(editor().value));
        """,
    )

    logged = next(e["args"] for e in result.console if e["args"][0] == "editor")
    assert json.loads(logged[1]) == expected
