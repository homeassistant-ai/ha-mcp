"""A helper's flow steps are Home Assistant's own, unchanged (#3217, #3304).

Every form, string and stored option below is Core's: the server's client
talks to a real ``hass``, and the ``ha_mcp_tools`` component runs each step
through Core's own flow tools, whose formatter presents the form.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import probatio
import pytest
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers.schema_config_entry_flow import (
    SchemaConfigFlowHandler,
    SchemaFlowFormStep,
)
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant.common import (
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._core_setup import install_custom_helper
from .._flow_step_core import assert_is_cores_step, core_formatted_step
from .._mock_flow_integration import answer_translations, mock_flow_integration


def _by_name(fields: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in fields}


# --- compensation (#3304) -------------------------------------------------------

_COMPENSATION_SETUP = {"name": "Corrected", "entity_id": "sensor.raw"}
_DATAPOINTS = [
    {"uncompensated_value": 1.0, "compensated_value": 2.0},
    {"uncompensated_value": 2.0, "compensated_value": 4.0},
]


async def test_compensation_s_object_selector_in_a_section_comes_back_intact(
    hass: HomeAssistant, flow_step_client: HomeAssistantClient
) -> None:
    """Compensation's second form holds an object selector with fields in a
    section, which the hand-built form crashed on (#3304): the step is
    Core's own, and answering it creates the helper."""
    hass.states.async_set("sensor.raw", "1")
    tools = HelperConfigTools(flow_step_client)

    shown = await tools.ha_config_set_helper(
        helper_type="compensation", config=dict(_COMPENSATION_SETUP)
    )

    raw = await hass.config_entries.flow.async_init(
        "compensation", context={"source": "user"}
    )
    raw = await hass.config_entries.flow.async_configure(
        raw["flow_id"], dict(_COMPENSATION_SETUP)
    )
    expected = await core_formatted_step(hass, raw, "compensation")
    hass.config_entries.flow.async_abort(raw["flow_id"])
    assert_is_cores_step(shown["step"], expected, same_flow=False)
    section = _by_name(shown["step"]["fields"])["polynomial_config"]
    data_points = _by_name(section["schema"])["data_points"]
    assert set(data_points["selector"]["object"]["fields"]) == {
        "uncompensated_value",
        "compensated_value",
    }

    created = await tools.ha_config_set_helper(
        helper_type="compensation",
        flow_id=shown["flow_id"],
        config={"polynomial_config": {"data_points": _DATAPOINTS, "degree": 1}},
    )

    entry = hass.config_entries.async_get_entry(created["entry_id"])
    assert entry is not None
    assert entry.options["polynomial_config"]["data_points"] == _DATAPOINTS


# --- later forms ------------------------------------------------------------------


async def test_a_later_form_carries_core_s_label_and_help(
    hass: HomeAssistant, flow_step_client: HomeAssistantClient
) -> None:
    """A form the flow shows after the first one is described up front with
    the label and help text Core gives each of its fields."""
    result = await HelperConfigTools(flow_step_client).ha_config_list_helpers(
        "statistics", describe=True
    )

    strings = await async_get_translations(hass, "en", "config", ["statistics"])
    step = "component.statistics.config.step.options"
    options = next(f for f in result["later_forms"] if f["step_id"] == "options")
    precision = _by_name(options["data_schema"])["precision"]
    assert precision["label"] == strings[f"{step}.data.precision"]
    assert precision["description"] == strings[f"{step}.data_description.precision"]


_LATER_FORM_HELPER = "flow_format_later_form_probe"


class _LaterFormFlow(SchemaConfigFlowHandler):
    """A helper whose second form suggests a stored password."""

    config_flow: Mapping[str, SchemaFlowFormStep] = {
        "user": SchemaFlowFormStep(
            probatio.Schema({probatio.Required("name"): TextSelector()}),
            next_step="extra",
        ),
        "extra": SchemaFlowFormStep(
            probatio.Schema(
                {
                    probatio.Optional(
                        "api_key", description={"suggested_value": "hunter2"}
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
                }
            )
        ),
    }

    def async_config_entry_title(self, options: Mapping[str, Any]) -> str:
        return "probe"


@pytest.mark.usefixtures("redact_on")
async def test_a_later_forms_suggested_password_is_redacted(
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enable_custom_integrations: None,
) -> None:
    """A password a later form suggests stays withheld in the describe."""
    install_custom_helper(tmp_path, monkeypatch, _LATER_FORM_HELPER)
    mock_integration(hass, MockModule(_LATER_FORM_HELPER))
    mock_platform(hass, f"{_LATER_FORM_HELPER}.config_flow", None)

    with mock_config_flow(_LATER_FORM_HELPER, _LaterFormFlow):
        result = await HelperConfigTools(flow_step_client).ha_config_list_helpers(
            _LATER_FORM_HELPER, describe=True
        )

    (later,) = result["later_forms"]
    assert later["step_id"] == "extra"
    assert "hunter2" not in json.dumps(result)


# --- Core's language ---------------------------------------------------------------

_LANGUAGE_PROBE = "flow_format_language_probe"


def _language_strings(title: str, submit: str, unit_a: str) -> dict[str, Any]:
    return {
        "config": {"step": {"user": {"title": title, "submit": submit}}},
        "selector": {"unit": {"options": {"a": unit_a}}},
    }


class _LanguageFlow(ConfigFlow):
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required("unit"): SelectSelector(
                        SelectSelectorConfig(options=["a", "b"], translation_key="unit")
                    )
                }
            ),
        )


async def test_a_flows_texts_are_in_core_s_language(
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a German Home Assistant the texts beside Core's step (the submit
    label, a select's option labels) are German too, not English."""
    answer_translations(hass)
    english = _language_strings("Connect", "Save", "Amps")
    mock_flow_integration(hass, _LANGUAGE_PROBE, tmp_path, monkeypatch, english)
    folder = (
        tmp_path / "homeassistant" / "components" / _LANGUAGE_PROBE / "translations"
    )
    german = _language_strings("Verbinden", "Speichern", "Ampere")
    (folder / "de.json").write_text(json.dumps(german), encoding="utf-8")
    await hass.config.async_update(language="de")
    tools = IntegrationTools(flow_step_client)

    with mock_config_flow(_LANGUAGE_PROBE, _LanguageFlow):
        result = await tools.ha_set_integration(domain=_LANGUAGE_PROBE)

    step = result["step"]
    assert (step["title"], step["submit"]) == ("Verbinden", "Speichern")
    assert _by_name(step["fields"])["unit"]["option_labels"] == {"a": "Ampere"}
    await tools.ha_set_integration(
        domain=_LANGUAGE_PROBE, flow_id=result["flow_id"], abort=True
    )
