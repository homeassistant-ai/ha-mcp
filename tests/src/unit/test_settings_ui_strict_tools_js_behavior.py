"""JSDOM coverage for the per-tool list under strict best-practices mode (#3517).

The row comes from the advanced cache (section ``strict_bps``) and renders under
the strict mode toggle. The setting holds the tools that need no key, so the
page ticks every other tool and saves the unticked ones.
"""

from __future__ import annotations

import json
import re

import pytest

from ._js_harness import HarnessResult, _assert_clean_init, run_script
from ._settings_ui_dom import DEFAULT_FETCHES, MIN_DOM

TOOLS = ["ha_config_set_automation", "ha_call_service", "ha_manage_pipeline"]

READ_BOXES = """
  document.querySelectorAll('.tool-checklist input').forEach(i =>
    console.log('box', i.name.split(':')[2], i.checked, i.disabled));
"""


def _flag(value: bool, env_var: str) -> dict:
    return {
        "value": value,
        "origin": "default",
        "editable": True,
        "type": "bool",
        "env_var": env_var,
    }


def _payloads(*, parent: bool = True, strict: bool = True, value: str = "") -> dict:
    return {
        **DEFAULT_FETCHES,
        "/api/settings/features": {
            "status": 200,
            "json": {
                "flags": {
                    "enable_mandatory_bps": _flag(parent, "ENABLE_MANDATORY_BPS"),
                    "enable_strict_mandatory_bps": _flag(
                        strict, "ENABLE_STRICT_MANDATORY_BPS"
                    ),
                },
                "beta_sub_flags": [],
            },
        },
        "/api/settings/advanced": {
            "status": 200,
            "json": {
                "fields": [
                    {
                        "field": "strict_bps_ungated_tools",
                        "env_var": "STRICT_BPS_UNGATED_TOOLS",
                        "value": value,
                        "type": "str",
                        "section": "strict_bps",
                        "origin": "default",
                        "editable": True,
                        "options": TOOLS,
                    }
                ]
            },
        },
    }


def _run(settings_script: str, payloads: dict, act: str = "") -> HarnessResult:
    result = run_script(
        settings_script,
        initial_html=MIN_DOM,
        fetch_map=payloads,
        invoke="await new Promise(r => setTimeout(r, 300));" + act + READ_BOXES,
    )
    _assert_clean_init(result)
    return result


def _boxes(result: HarnessResult) -> dict[str, tuple[bool, bool]]:
    """Each tool's (ticked, disabled)."""
    return {
        e["args"][1]: (e["args"][2] == "true", e["args"][3] == "true")
        for e in result.console
        if e["args"][0] == "box"
    }


def _click(tool: str) -> str:
    return f"document.querySelector('[name$=\":{tool}\"]').click();"


def test_every_tool_is_ticked_except_the_ones_the_setting_names(
    settings_script: str,
) -> None:
    result = _run(settings_script, _payloads(value="ha_call_service"))

    assert _boxes(result) == {
        "ha_config_set_automation": (True, False),
        "ha_call_service": (False, False),
        "ha_manage_pipeline": (True, False),
    }


@pytest.mark.parametrize(("parent", "strict"), [(False, True), (True, False)])
def test_the_list_is_read_only_while_strict_mode_is_not_in_force(
    settings_script: str, parent: bool, strict: bool
) -> None:
    result = _run(settings_script, _payloads(parent=parent, strict=strict))

    assert _boxes(result) == dict.fromkeys(TOOLS, (True, True))
    assert re.search(r'class="[^"]*strict-tools-sub[^"]*dimmed', result.dom)


def test_unticking_two_tools_saves_both_as_needing_no_key(settings_script: str) -> None:
    """A second edit before the first is saved must not drop the first."""
    act = (
        _click("ha_manage_pipeline")
        + _click("ha_call_service")
        + "await new Promise(r => setTimeout(r, 1500));"
    )
    result = _run(settings_script, _payloads(), act)

    saves = [
        json.loads(f["body"])
        for f in result.fetches_to("/api/settings/advanced")
        if f.get("method") == "POST"
    ]
    assert saves == [{"strict_bps_ungated_tools": "ha_call_service,ha_manage_pipeline"}]


def test_a_tool_unticked_while_the_last_edit_is_saving_is_saved_too(
    settings_script: str,
) -> None:
    """The page showed both tools as unticked with only the first one saved."""
    slow_saves = """
      const send = window.fetch;
      window.fetch = async (url, options) => {
        const reply = await send(url, options);
        if (options?.method === 'POST') await new Promise(r => setTimeout(r, 2000));
        return reply;
      };
    """
    wait = "await new Promise(r => setTimeout(r, {ms}));"
    act = (
        slow_saves
        + _click("ha_call_service")
        + wait.format(ms=1500)
        + _click("ha_manage_pipeline")
        + wait.format(ms=6000)
    )
    result = _run(settings_script, _payloads(), act)

    saves = [
        json.loads(f["body"])["strict_bps_ungated_tools"]
        for f in result.fetches_to("/api/settings/advanced")
        if f.get("method") == "POST"
    ]
    assert saves == ["ha_call_service", "ha_call_service,ha_manage_pipeline"]


def test_a_refused_list_goes_back_to_the_saved_tools(settings_script: str) -> None:
    """The focus in the list holds back the reload that would redraw it."""
    payloads = _payloads(value="ha_call_service")
    payloads["/api/settings/advanced"] = {
        "byMethod": {
            "GET": payloads["/api/settings/advanced"],
            "POST": {"status": 400, "json": {"error": {"message": "refused"}}},
        }
    }
    act = (
        "document.querySelector('.tool-checklist input').focus();"
        + _click("ha_manage_pipeline")
        + "await saveAdvancedSettings();"
        + _click("ha_config_set_automation")
        + "console.log('pending', _advancedDirty.strict_bps_ungated_tools);"
        + _click("ha_config_set_automation")
    )
    result = _run(settings_script, payloads, act)

    assert _boxes(result) == {
        "ha_config_set_automation": (True, False),
        "ha_call_service": (False, False),
        "ha_manage_pipeline": (True, False),
    }
    assert [e["args"][1] for e in result.console if e["args"][0] == "pending"] == [
        "ha_config_set_automation,ha_call_service"
    ]


def test_a_list_set_by_the_environment_cannot_be_edited(settings_script: str) -> None:
    payloads = _payloads()
    row = payloads["/api/settings/advanced"]["json"]["fields"][0]
    row.update(origin="env", editable=False)

    assert _boxes(_run(settings_script, payloads)) == dict.fromkeys(TOOLS, (True, True))


def test_a_tool_unticked_while_the_list_reloads_stays_unticked(
    settings_script: str,
) -> None:
    act = f"""
      const send = window.fetch;
      let release;
      const released = new Promise(r => {{ release = r; }});
      const reloading = new Promise(asked => {{
        window.fetch = globalThis.fetch = async (url, options) => {{
          if (url.includes('settings/advanced') && options?.method !== 'POST') {{
            asked();
            await released;
          }}
          return send(url, options);
        }};
      }});
      {_click("ha_call_service")}
      await reloading;
      {_click("ha_manage_pipeline")}
      release();
      await new Promise(r => setTimeout(r, 100));
    """
    assert _boxes(_run(settings_script, _payloads(), act)) == {
        "ha_config_set_automation": (True, False),
        "ha_call_service": (False, False),
        "ha_manage_pipeline": (False, False),
    }


def _flip(flag: str) -> str:
    return f"document.querySelector('[name=\"feature:{flag}\"]').click();"


def test_turning_strict_mode_on_unlocks_the_list(settings_script: str) -> None:
    result = _run(
        settings_script, _payloads(strict=False), _flip("enable_strict_mandatory_bps")
    )

    assert _boxes(result) == dict.fromkeys(TOOLS, (True, False))


def test_turning_strict_mode_off_locks_the_list_and_keeps_an_unsaved_edit(
    settings_script: str,
) -> None:
    result = _run(
        settings_script,
        _payloads(),
        _click("ha_call_service") + _flip("enable_strict_mandatory_bps"),
    )

    assert _boxes(result) == {
        "ha_config_set_automation": (True, True),
        "ha_call_service": (False, True),
        "ha_manage_pipeline": (True, True),
    }


@pytest.mark.parametrize("refused", ["enable_strict_mandatory_bps", "redact_secrets"])
def test_a_toggle_the_server_refuses_goes_back(
    settings_script: str, refused: str
) -> None:
    """The server refuses strict mode while its guide tool is disabled. The page
    showed the mode as on and unlocked the list, with nothing gated."""
    payloads = _payloads(strict=False)
    loaded = payloads["/api/settings/features"]
    loaded["json"]["flags"]["redact_secrets"] = _flag(False, "REDACT_SECRETS")
    payloads["/api/settings/features"] = {
        "byMethod": {
            "GET": loaded,
            "POST": {"status": 409, "json": {"error": {"message": "refused"}}},
        }
    }
    read = f"""
      await new Promise(r => setTimeout(r, 500));
      const flag = document.querySelector('[name="feature:{refused}"]');
      console.log('flag', flag.checked);
    """
    result = _run(settings_script, payloads, _flip(refused) + read)

    assert [e["args"][1] for e in result.console if e["args"][0] == "flag"] == ["false"]
    assert _boxes(result) == dict.fromkeys(TOOLS, (True, True))


def test_flipping_strict_mode_leaves_an_earlier_toggle_where_it_was_put(
    settings_script: str,
) -> None:
    """Strict mode redraws the panel, which drew a toggle switched before it at
    the value the page had loaded."""
    payloads = _payloads()
    flags = payloads["/api/settings/features"]["json"]["flags"]
    flags["enable_tool_search"] = _flag(False, "ENABLE_TOOL_SEARCH")
    read = """
      const search = document.querySelector('[name="feature:enable_tool_search"]');
      console.log('search', search.checked);
    """
    result = _run(
        settings_script,
        payloads,
        _flip("enable_tool_search") + _flip("enable_strict_mandatory_bps") + read,
    )

    assert [e["args"][1] for e in result.console if e["args"][0] == "search"] == [
        "true"
    ]
