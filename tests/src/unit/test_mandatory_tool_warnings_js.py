"""Mandatory display overrides disable requests without rewriting saved states."""

import json
import re

import pytest

from ._js_harness import _assert_clean_init, run_script
from ._settings_ui_dom import DEFAULT_FETCHES, MIN_DOM


@pytest.mark.parametrize("env_disabled", [False, True])
@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize(
    "name", ["ha_manage_backup", "ha_get_state", "ha_get_skill_guide"]
)
def test_ignored_disable_renders_enabled_and_roundtrips(
    env_disabled: bool, read_only: bool, name: str, settings_script: str
) -> None:
    result = run_script(
        settings_script,
        initial_html=MIN_DOM,
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/tools": {
                "byMethod": {
                    "GET": {
                        "status": 200,
                        "json": {
                            "tools": [
                                {
                                    "name": name,
                                    "primary_tag": "System",
                                    "category": "read",
                                }
                            ],
                            "states": {name: "disabled"},
                            "env_pinned": {name: "disabled"} if env_disabled else {},
                            "bps_locked_tools": [name]
                            if name == "ha_get_skill_guide"
                            else [],
                            "ignored_disabled_tools": [name],
                        },
                    },
                    "POST": {
                        "status": 200,
                        "json": {"success": True, "restart_required": False},
                    },
                }
            },
        },
        invoke=(
            "await new Promise(r => setTimeout(r, 250)); "
            f"readOnlyState.enabled = {json.dumps(read_only)}; "
            "render(); await saveConfig();"
        ),
    )
    _assert_clean_init(result)
    enabled = re.search(rf'<input[^>]*name="tool:{name}:enabled"[^>]*>', result.dom)
    assert enabled is not None
    assert "checked" in enabled.group()
    assert "disabled" in enabled.group()
    assert "Disable request ignored" in result.dom
    assert "1 enabled" in result.dom
    assert "0 disabled" in result.dom
    posts = [
        call
        for call in result.fetches_to("/api/settings/tools")
        if call["method"] == "POST"
    ]
    assert len(posts) == 1
    assert json.loads(posts[0]["body"])["states"][name] == "disabled"


GUIDE, OTHER = "ha_get_skill_guide", "ha_get_zone"


def _tools(locked: list[str], guide_exposed: bool, overrides: dict) -> dict:
    return {
        "status": 200,
        "json": {
            "tools": [
                {"name": name, "primary_tag": "System", "category": "read"}
                for name in (GUIDE, OTHER)
            ],
            "states": {GUIDE: "pinned"},
            "env_pinned": {},
            "llm_api": {GUIDE: guide_exposed, OTHER: True},
            "llm_api_overrides": overrides,
            "llm_api_available": True,
            "bps_locked_tools": locked,
        },
    }


def _switch_strict_mode(
    settings_script: str, strict: bool, answers: list[dict], invoke: str
):
    """Load the page with strict mode at ``strict``, then run ``invoke``."""

    def flag(value: bool, env_var: str) -> dict:
        return {
            "value": value,
            "origin": "default",
            "editable": True,
            "type": "bool",
            "env_var": env_var,
        }

    result = run_script(
        settings_script,
        initial_html=MIN_DOM,
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/tools": {
                "byMethod": {
                    "GET": {"responses": answers},
                    "POST": {"status": 200, "json": {"success": True}},
                }
            },
            "/api/settings/features": {
                "status": 200,
                "json": {
                    "flags": {
                        "enable_mandatory_bps": flag(True, "ENABLE_MANDATORY_BPS"),
                        "enable_strict_mandatory_bps": flag(
                            strict, "ENABLE_STRICT_MANDATORY_BPS"
                        ),
                    },
                    "beta_sub_flags": [],
                },
            },
        },
        invoke=f"""
          await new Promise(r => setTimeout(r, 300));
          const box = name => document.querySelector(`[name="${{name}}"]`);
          {invoke}
        """,
    )
    _assert_clean_init(result)
    return result


@pytest.mark.parametrize(
    "toggle", ["enable_mandatory_bps", "enable_strict_mandatory_bps"]
)
def test_turning_strict_mode_off_unlocks_the_guides_row_without_a_reload(
    toggle: str, settings_script: str
) -> None:
    """The page told the user to turn strict mode off first, then kept the
    guide's switches locked. Strict mode is off without its parent too. An edit not saved yet on another tool stays."""
    stored = {GUIDE: False}
    result = _switch_strict_mode(
        settings_script,
        True,
        [_tools([GUIDE], True, stored), _tools([], False, stored)],
        f"""
          box('tool:{OTHER}:llm').click();
          box('feature:{toggle}').click();
          await new Promise(r => setTimeout(r, 300));
          for (const name of ['tool:{GUIDE}:enabled', 'tool:{GUIDE}:llm', 'tool:{OTHER}:llm'])
            console.log('box', name, box(name).checked, box(name).disabled);
        """,
    )

    boxes = {
        e["args"][1]: (e["args"][2], e["args"][3])
        for e in result.console
        if e["args"][0] == "box"
    }
    assert boxes == {
        f"tool:{GUIDE}:enabled": ("true", "false"),
        f"tool:{GUIDE}:llm": ("false", "false"),
        f"tool:{OTHER}:llm": ("false", "false"),
    }


@pytest.mark.parametrize("field", ["llm", "enabled"])
def test_an_unsaved_edit_of_the_guide_is_dropped_when_strict_mode_locks_it(
    field: str, settings_script: str
) -> None:
    """The server refuses that edit, and with it every later save of the tab."""
    result = _switch_strict_mode(
        settings_script,
        False,
        [_tools([], True, {}), _tools([GUIDE], True, {})],
        f"""
          box('tool:{OTHER}:llm').click();
          box('tool:{GUIDE}:{field}').click();
          box('feature:enable_strict_mandatory_bps').click();
          await new Promise(r => setTimeout(r, 1200));
        """,
    )

    saves = [
        json.loads(call["body"])
        for call in result.fetches_to("/api/settings/tools")
        if call["method"] == "POST"
    ]
    assert saves == [{"states": {GUIDE: "pinned"}, "llm_api": {OTHER: False}}]


@pytest.mark.parametrize("strict", [True, False])
def test_the_skill_guides_agent_switch_is_locked_on_in_strict_mode(
    strict: bool, settings_script: str
) -> None:
    """Switching it off was saved, and took the strict-mode key from every
    conversation agent."""
    guide = "ha_get_skill_guide"
    result = run_script(
        settings_script,
        initial_html=MIN_DOM,
        fetch_map={
            **DEFAULT_FETCHES,
            "/api/settings/tools": {
                "status": 200,
                "json": {
                    "tools": [
                        {"name": guide, "primary_tag": "System", "category": "read"}
                    ],
                    "states": {},
                    "env_pinned": {},
                    "llm_api": {guide: True},
                    "llm_api_available": True,
                    "bps_locked_tools": [guide] if strict else [],
                },
            },
        },
        invoke="await new Promise(r => setTimeout(r, 250));",
    )
    _assert_clean_init(result)
    switch = re.search(rf'<input[^>]*name="tool:{guide}:llm"[^>]*>', result.dom)
    assert switch is not None
    assert "checked" in switch.group()
    assert ("disabled" in switch.group()) is strict
