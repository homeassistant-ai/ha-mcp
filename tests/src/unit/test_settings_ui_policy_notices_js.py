"""The page's error notices about tool security policies, run in jsdom.

Each one reports a state in which the switches do not show what the user chose.
"""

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


def _shown(
    settings_script: str, features: dict[str, Any], notice_id: str, act: str = ""
) -> tuple[bool, str]:
    """Load the page on ``features``, run ``act``; the notice's state and text."""
    result = run_script(
        settings_script,
        initial_html=f'{MIN_DOM}<div id="{notice_id}"></div>',
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/features": {"status": 200, "json": features},
        },
        invoke=f"""
          await window.loadPolicyState();
          await new Promise(r => setTimeout(r, 200));
          {act}
          const notice = document.getElementById('{notice_id}');
          document.body.setAttribute('data-shown',
            String(notice.classList.contains('show')));
          document.body.setAttribute('data-text', notice.textContent);
        """,
    )
    _assert_clean_init(result)
    return probe(result, "shown") == "true", probe(result, "text") or ""


@pytest.mark.parametrize("enabled", [True, False])
def test_failsafe_mode_shows_only_while_policies_are_on(
    settings_script: str, enabled: bool
) -> None:
    """Policies that failed to load hold every call. The page has to say why,
    and has nothing to report while they are off."""
    features = _features(enabled, policies_failsafe=True)

    shown, _ = _shown(settings_script, features, "policyFailsafeNotice")

    assert shown is enabled


def test_the_server_settings_switch_shows_failsafe_mode_too(
    settings_script: str,
) -> None:
    """The same switch sits on that tab, and applies there just as soon."""
    act = f"""
      window.fetch = async (_url, init) => ({{
        ok: true, status: 200,
        json: async () => init && init.method === 'POST'
          ? {{success: true}} : {json.dumps(_features(True, policies_failsafe=True))},
      }});
      const box = document.querySelector('input[name="feature:{FLAG}"]');
      box.checked = true;
      box.dispatchEvent(new Event('change'));
      await new Promise(r => setTimeout(r, 200));
    """

    shown, _ = _shown(
        settings_script,
        _features(False, policies_failsafe=True),
        "policyFailsafeNotice",
        act,
    )

    assert shown


def test_failsafe_mode_stays_shown_when_the_next_read_fails(
    settings_script: str,
) -> None:
    """The save says policies are on, and nothing says they loaded since."""
    act = f"""
      window.fetch = async (_url, init) => {{
        if (!(init && init.method === 'POST')) throw new Error('offline');
        return {{ok: true, status: 200,
          json: async () => ({{success: true, applied: {{{FLAG}: true}}}})}};
      }};
      const box = document.getElementById('policy-master-toggle');
      box.checked = true;
      box.dispatchEvent(new Event('change'));
      await new Promise(r => setTimeout(r, 200));
    """

    shown, _ = _shown(
        settings_script,
        _features(False, policies_failsafe=True),
        "policyFailsafeNotice",
        act,
    )

    assert shown


@pytest.mark.parametrize("error", ["bad byte", None])
def test_an_unreadable_settings_file_is_reported(
    settings_script: str, error: str | None
) -> None:
    shown, text = _shown(
        settings_script,
        _features(True, settings_file_error=error),
        "settingsFileNotice",
    )

    assert shown is (error is not None)
    assert ("cannot be read (bad byte)" in text) is shown


@pytest.mark.parametrize("failed", [True, False])
def test_failed_event_approvals_are_reported(
    settings_script: str, failed: bool
) -> None:
    shown, _ = _shown(
        settings_script,
        _features(True, event_approvals_failed=failed),
        "policyEventsFailedNotice",
    )

    assert shown is failed
