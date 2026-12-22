"""What the page says when the policy switch or its settings file changes, in jsdom."""

from __future__ import annotations

import json
from typing import Any

import pytest

from ._js_harness import _assert_clean_init, run_script
from ._settings_ui_dom import DEFAULT_FETCHES, MIN_DOM
from ._settings_ui_js_helpers import probe

FLAG = "enable_tool_security_policies"


def _features(enabled: bool, **state: Any) -> dict[str, Any]:
    entry = {"value": enabled, "origin": "default", "editable": True, "type": "bool"}
    return {"flags": {FLAG: entry}, "beta_sub_flags": [], **state}


def test_the_server_settings_switch_updates_the_other_tabs(
    settings_script: str,
) -> None:
    """It applies at once, and the Policies tab went on saying "off"."""
    result = run_script(
        settings_script,
        initial_html=(
            f'{MIN_DOM}<div id="policy-pending-list"></div>'
            '<div id="policy-pending-announcement"></div>'
        ),
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/features": {"status": 200, "json": _features(False)},
            "/api/policy/pending": {"status": 200, "json": {"pending": []}},
        },
        invoke=f"""
          await new Promise(r => setTimeout(r, 200));
          const list = document.getElementById('policy-pending-list');
          await window.policyLoadPending();
          document.body.setAttribute('data-before', list.textContent);
          const real = window.fetch;
          window.fetch = async (url, init) =>
            !String(url).includes('/api/settings/features') ? real(url, init) : {{
              ok: true, status: 200,
              json: async () => init && init.method === 'POST'
                ? {{success: true}} : {json.dumps(_features(True))},
            }};
          const box = document.querySelector('input[name="feature:{FLAG}"]');
          box.checked = true;
          box.dispatchEvent(new Event('change'));
          await new Promise(r => setTimeout(r, 200));
          await window.policyLoadPending();
          document.body.setAttribute('data-after', list.textContent);
        """,
    )
    _assert_clean_init(result)
    assert "Tool Security Policies is off" in (probe(result, "before") or "")
    assert probe(result, "after") == "No pending approvals."


@pytest.mark.parametrize("error", ["bad byte", None])
def test_an_unreadable_settings_file_is_reported(
    settings_script: str, error: str | None
) -> None:
    """The switches show stand-in values then, not what the user chose."""
    features = _features(True, settings_file_error=error)
    result = run_script(
        settings_script,
        initial_html=f'{MIN_DOM}<div id="settingsFileNotice"></div>',
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/features": {"status": 200, "json": features},
        },
        invoke="""
          await window.loadPolicyState();
          const notice = document.getElementById('settingsFileNotice');
          document.body.setAttribute('data-shown',
            String(notice.classList.contains('show')));
          document.body.setAttribute('data-text', notice.textContent);
        """,
    )
    _assert_clean_init(result)
    shown = probe(result, "shown") == "true"
    assert shown is (error is not None)
    assert ("cannot be read (bad byte)" in (probe(result, "text") or "")) is shown
