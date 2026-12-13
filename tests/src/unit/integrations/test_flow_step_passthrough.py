"""The flow tools return Core's own formatted step, whatever the form holds (#3304).

Each test has Core start and format the same step itself
(``_flow_step_core``) and compares that with the tool's ``step``: a key the
tools drop, rename or rebuild, or a selector shape they cannot carry, fails
here. The cases come from Core's own lists (its helper flows, its selector
registry), so a helper or selector Core adds is covered without a test change.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from importlib.resources import files
from pathlib import Path
from typing import Any, cast

import probatio
import pytest
from homeassistant import config_entries
from homeassistant.components.recorder import Recorder
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, SectionConfig, section
from homeassistant.generated.config_flows import FLOWS
from homeassistant.helpers.schema_config_entry_flow import (
    SchemaConfigFlowHandler,
    SchemaFlowFormStep,
)
from homeassistant.helpers.selector import SELECTORS, Selector
from pytest_homeassistant.common import mock_config_flow

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._flow_step_core import (
    assert_is_cores_step,
    core_formatted_step,
    core_view_of_open_flow,
)
from .._mock_flow_integration import mock_flow_integration


def _depends_on_recorder(helper_type: str) -> bool:
    manifest = files("homeassistant.components").joinpath(helper_type, "manifest.json")
    return "recorder" in json.loads(manifest.read_text()).get("dependencies", [])


_HELPER_TYPES = sorted(FLOWS["helper"])
_RECORDER_HELPERS = [h for h in _HELPER_TYPES if _depends_on_recorder(h)]
_PLAIN_HELPERS = [h for h in _HELPER_TYPES if h not in _RECORDER_HELPERS]

_SOURCES = {
    "sensor.source": ("21.5", {"unit_of_measurement": "°C"}),
    "binary_sensor.door": ("on", {}),
    "switch.heater": ("off", {}),
}

# Real answers to the first form of every helper flow that has a later form.
_FIRST_FORM_ANSWERS: dict[str, dict[str, Any]] = {
    "compensation": {"name": "Compensated", "entity_id": "sensor.source"},
    "filter": {"name": "Filtered", "entity_id": "sensor.source", "filter": "lowpass"},
    "generic_thermostat": {
        "name": "Office",
        "ac_mode": False,
        "target_sensor": "sensor.source",
        "heater": "switch.heater",
    },
    "history_stats": {
        "name": "Door open",
        "entity_id": "binary_sensor.door",
        "type": "time",
    },
    "otp": {"name": "Login code", "new_token": True},
    "statistics": {"name": "Mean", "entity_id": "sensor.source"},
    "trend": {"name": "Rising", "entity_id": "sensor.source"},
}


def _has_later_form(helper_type: str, first_step: str) -> bool:
    """Whether Core declares a form after ``first_step`` of the helper's flow."""
    handler = config_entries.HANDLERS[helper_type]
    if issubclass(handler, SchemaConfigFlowHandler):
        step = handler.config_flow[first_step]
        return isinstance(step, SchemaFlowFormStep) and step.next_step is not None
    return sum(name.startswith("async_step_") for name in vars(handler)) > 1


async def _core_preview(
    hass: HomeAssistant, helper_type: str, menu_choice: str | None
) -> dict[str, Any]:
    manager = hass.config_entries.flow
    step = await manager.async_init(
        helper_type, context={"source": config_entries.SOURCE_USER}
    )
    if menu_choice is not None:
        step = await manager.async_configure(
            step["flow_id"], {"next_step_id": menu_choice}
        )
    formatted = await core_formatted_step(hass, step, helper_type)
    manager.async_abort(step["flow_id"])
    return formatted


async def _menu_choices(hass: HomeAssistant, helper_type: str) -> list[str | None]:
    """No choice, then every option of the menu the flow opens with."""
    manager = hass.config_entries.flow
    first = await manager.async_init(
        helper_type, context={"source": config_entries.SOURCE_USER}
    )
    manager.async_abort(first["flow_id"])
    if first["type"] is FlowResultType.MENU:
        return [None, *cast(Iterable[str], first["menu_options"])]
    return [None]


async def _check_helper_flow(
    hass: HomeAssistant, flow_step_client: HomeAssistantClient, helper_type: str
) -> None:
    for entity_id, (state, attributes) in _SOURCES.items():
        hass.states.async_set(entity_id, state, attributes)
    tools = HelperConfigTools(flow_step_client)
    for choice in await _menu_choices(hass, helper_type):
        core = await _core_preview(hass, helper_type, choice)
        shown = await tools.ha_config_list_helpers(
            helper_type=helper_type, describe=True, menu_choice=choice
        )
        assert_is_cores_step(shown["step"], core, same_flow=False)

        if choice is None and core["type"] == "menu":
            continue
        if not _has_later_form(helper_type, choice or "user"):
            continue
        assert helper_type in _FIRST_FORM_ANSWERS, (
            f"Core declares a form after the first one of {helper_type}: add real "
            "answers to its first form to _FIRST_FORM_ANSWERS"
        )
        opened = await tools.ha_config_set_helper(
            helper_type=helper_type,
            menu_choice=choice,
            config=dict(_FIRST_FORM_ANSWERS[helper_type]),
        )
        flow_id = opened["flow_id"]
        core_next = await core_view_of_open_flow(
            hass, hass.config_entries.flow, flow_id, helper_type
        )
        hass.config_entries.flow.async_abort(flow_id)
        assert core_next["type"] == "form"
        assert core_next["step_id"] != core["step_id"]
        assert_is_cores_step(opened["step"], core_next, same_flow=True)


@pytest.mark.parametrize("helper_type", _PLAIN_HELPERS)
async def test_helper_forms_reach_the_caller_as_core_shows_them(
    hass: HomeAssistant, flow_step_client: HomeAssistantClient, helper_type: str
) -> None:
    """Every helper flow Core lists, each option of its opening menu and the
    form after its first: a field, label, help text or selector shape the
    tools lose or crash on (#3304: compensation's data points) fails."""
    await _check_helper_flow(hass, flow_step_client, helper_type)


@pytest.mark.parametrize("helper_type", _RECORDER_HELPERS)
async def test_recorder_helper_forms_reach_the_caller_as_core_shows_them(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    helper_type: str,
) -> None:
    """The helper flows whose integration needs the recorder to start."""
    await _check_helper_flow(hass, flow_step_client, helper_type)


_SWEEP_DOMAIN = "flow_step_sweep"

# Configs for the selectors Core cannot build from an empty one.
_SELECTOR_CONFIGS: dict[str, dict[str, Any]] = {
    "attribute": {"entity_id": "sensor.source"},
    "automation_behavior": {"mode": "trigger"},
    "choose": {"choices": {"text": {"selector": {"text": {}}}}},
    "constant": {"value": True, "label": "Enabled"},
    "device_class": {"domain": "sensor"},
    "file": {"accept": ".txt"},
    "numeric_threshold": {"mode": "is"},
    "qr_code": {"data": "https://example.invalid/pair"},
    "select": {"options": ["low", "high"]},
}

# The #3304 shape: an object whose items have fields of their own.
_OBJECT_WITH_FIELDS: dict[str, Any] = {
    "multiple": True,
    "label_field": "uncompensated_value",
    "fields": {
        "uncompensated_value": {"required": True, "selector": {"number": {}}},
        "compensated_value": {"required": True, "selector": {"number": {}}},
        "note": {"selector": {"text": {}}},
    },
}

_SELECTOR_CASES = [
    pytest.param(kind, _SELECTOR_CONFIGS.get(kind, {}), id=kind)
    for kind in sorted(SELECTORS)
] + [pytest.param("object", _OBJECT_WITH_FIELDS, id="object_with_fields")]


def _selector(kind: str, config: dict[str, Any]) -> Selector[Any]:
    try:
        built: Selector[Any] = SELECTORS[kind](config)
    except probatio.Invalid as err:
        pytest.fail(
            f"Core cannot build the {kind!r} selector from {config!r} ({err}): "
            "add a config for it to _SELECTOR_CONFIGS"
        )
    return built


def _flow_showing(form: probatio.Schema) -> type[ConfigFlow]:
    class OneFormFlow(ConfigFlow):
        VERSION = 1

        async def async_step_user(
            self, user_input: dict[str, Any] | None = None
        ) -> ConfigFlowResult:
            return self.async_show_form(step_id="user", data_schema=form)

    return OneFormFlow


@pytest.mark.parametrize(("kind", "config"), _SELECTOR_CASES)
async def test_every_selector_reaches_the_caller_as_core_shows_it(
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    config: dict[str, Any],
) -> None:
    """A form holding the selector on its own and inside a section: a
    selector the tools reshape or crash on (#3304: an object selector with
    ``fields``) fails."""
    selector = _selector(kind, config)
    form = probatio.Schema(
        {
            probatio.Optional("alone"): selector,
            probatio.Required("grouped"): section(
                probatio.Schema({probatio.Optional("inside"): selector}),
                SectionConfig(collapsed=False),
            ),
        }
    )
    mock_flow_integration(hass, _SWEEP_DOMAIN, tmp_path, monkeypatch)

    with mock_config_flow(_SWEEP_DOMAIN, _flow_showing(form)):
        opened = await IntegrationTools(flow_step_client).ha_set_integration(
            domain=_SWEEP_DOMAIN
        )
        flow_id = opened["flow_id"]
        core = await core_view_of_open_flow(
            hass, hass.config_entries.flow, flow_id, _SWEEP_DOMAIN
        )
        hass.config_entries.flow.async_abort(flow_id)

    assert_is_cores_step(opened["step"], core, same_flow=True)
