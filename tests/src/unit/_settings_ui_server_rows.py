"""The Server Settings rows in JSDOM, and a server that keeps what is saved."""

from __future__ import annotations

import json
from typing import Any

from ._js_harness import _assert_clean_init, run_script
from ._settings_ui_dom import DEFAULT_FETCHES, MIN_DOM


def _flag(value: bool | int, kind: str = "bool") -> dict:
    return {"value": value, "origin": "default", "editable": True, "type": kind}


_FLAGS = {
    "enable_tool_search": _flag(False),
    "tool_search_max_results": _flag(5, "int"),
    "enable_beta_features": _flag(True),
    "enable_code_mode": _flag(True),
    "enable_mandatory_bps": _flag(True),
    "enable_strict_mandatory_bps": _flag(False),
    "enable_tool_security_policies": _flag(False),
    "read_only_mode": _flag(False),
    "enable_filesystem_tools": _flag(True),
    "enable_yaml_config_editing": _flag(True),
    "enable_yaml_edit_confirm": _flag(True),
    "enable_yaml_packages_script": _flag(True),
    "redact_secrets": _flag(True),
}
_ADVANCED = [
    ("code_mode_max_duration", "beta_codemode"),
    ("code_mode_max_memory", "beta_codemode"),
    ("extra_yaml_write_keys", "beta_yamlkeys"),
    ("redact_app_option_keys", "redact_keys"),
    ("fuzzy_threshold", "search"),
]


def _run(settings_script: str, invoke: str, pinned: str | None = None) -> Any:
    """Run ``invoke``, in which ``reply`` answers every POST, and return ``shown``.

    An environment variable sets the flag ``pinned``.
    """
    flags = dict(_FLAGS)
    if pinned:
        flags[pinned] = {**flags[pinned], "origin": "env", "editable": False}
    result = run_script(
        settings_script,
        initial_html=MIN_DOM + '<div id="settingsFileNotice"></div>',
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/features": {
                "json": {
                    "flags": flags,
                    "beta_sub_flags": [
                        "enable_code_mode",
                        "enable_filesystem_tools",
                        "enable_yaml_config_editing",
                    ],
                }
            },
            "/api/settings/advanced": {
                "json": {
                    "fields": [
                        {"field": field, "section": section, **_flag(60, "int")}
                        for field, section in _ADVANCED
                    ]
                }
            },
            "/api/settings/fs-custom-paths": {
                "json": {"success": True, "available": True, "paths": ["www"]}
            },
        },
        invoke="""
            const wait = (ms) => new Promise(r => setTimeout(r, ms));
            await wait(300);
            const answer = (status, body) => ({
              ok: status < 400, status, json: async () => body,
            });
            let reply = async () => answer(200, {success: true});
            const load = globalThis.fetch;
            window.fetch = globalThis.fetch = (url, init) => (
              init && init.method === 'POST' ? reply(url, init) : load(url, init)
            );
            const flag = (name) => document.querySelector(`[name="feature:${name}"]`);
            const duration = () => document.querySelector(
              '[data-adv-field="code_mode_max_duration"]');
            const edit = (el, value, event) => {
              el.value = value;
              el.dispatchEvent(new Event(event, {bubbles: true}));
            };
            const editor = () => document.getElementById('fsCustomPathsInput');
            const status = () => document.getElementById('fsCustomPathsStatus');
            const button = () => document.getElementById('fsCustomPathsSave');
            let shown;
        """
        + invoke
        + "console.log('shown', JSON.stringify(shown));",
    )
    _assert_clean_init(result)
    logged = next(e["args"] for e in result.console if e["args"][0] == "shown")
    return json.loads(logged[1])


_LOST = "throw new Error('offline');"
# ``held`` is what the server has; a POST changes it and a GET reports it. With
# ``rereads`` false a GET gets no answer, with 503 it gets that status.
_SERVER = f"""
    const held = {json.dumps(_FLAGS)};
    let paths = {{available: false, reason: 'Filesystem tools are disabled.'}};
    let rereads = true;
    let slow = 0;
    let extra = {{}};
    const redraw = async () => {{
      ['featuresBody', 'betaBody'].forEach(id => {{
        document.getElementById(id).innerHTML = '';
      }});
      await loadFeatureFlags();
    }};
    window.fetch = globalThis.fetch = async (url, init) => {{
      if (url.includes('fs-custom-paths')) return answer(200, paths);
      if (!url.includes('/features')) return load(url, init);
      if (init?.method === 'POST') {{
        for (const [name, value] of Object.entries(JSON.parse(init.body).flags)) {{
          held[name].value = value;
        }}
        return answer(200, {{}});
      }}
      const status = rereads;
      const now = JSON.stringify({{flags: held, ...extra}});
      await wait(slow);
      if (status === 503) return answer(503, {{}});
      if (!status) throw new Error('offline');
      return answer(200, JSON.parse(now));
    }};
"""
