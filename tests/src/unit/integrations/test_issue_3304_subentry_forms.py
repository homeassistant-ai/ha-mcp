"""A subentry's reconfigure form with sections and object fields reaches the
caller whole, and an answer to it saves (#3304, ``local_openai``).

The calls are the ones the report made; the integration is a made-up one
whose subentry forms have the reported shape.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import probatio
import pytest
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigSubentryData,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import SectionConfig, section
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    ObjectSelector,
    ObjectSelectorConfig,
    ObjectSelectorField,
    TextSelector,
)
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._flow_step_core import (
    assert_is_cores_step,
    core_formatted_step,
    core_view_of_open_flow,
)

_DOMAIN = "issue_3304_llm"

_HEADERS = ObjectSelector(
    ObjectSelectorConfig(
        multiple=True,
        label_field="name",
        fields={
            "name": ObjectSelectorField(required=True, selector=TextSelector()),
            "value": ObjectSelectorField(required=True, selector=TextSelector()),
        },
    )
)
_SAMPLING = ObjectSelector(
    ObjectSelectorConfig(
        fields={
            "temperature": ObjectSelectorField(
                selector=NumberSelector(NumberSelectorConfig(min=0, max=2, step=0.1))
            ),
            "top_p": ObjectSelectorField(
                selector=NumberSelector(NumberSelectorConfig(min=0, max=1, step=0.05))
            ),
        },
    )
)

# Two subentry types, as ``local_openai`` has: each form holds a section and
# object selectors with ``fields``, at the top and inside the section.
_FORMS = {
    "conversation": probatio.Schema(
        {
            probatio.Required("model"): TextSelector(),
            probatio.Required("request"): section(
                probatio.Schema(
                    {
                        probatio.Optional("headers"): _HEADERS,
                        probatio.Optional("sampling"): _SAMPLING,
                    }
                ),
                SectionConfig(collapsed=True),
            ),
        }
    ),
    "ai_task_data": probatio.Schema(
        {
            probatio.Required("model"): TextSelector(),
            probatio.Optional("sampling"): _SAMPLING,
            probatio.Required("request"): section(
                probatio.Schema({probatio.Optional("headers"): _HEADERS}),
                SectionConfig(collapsed=False),
            ),
        }
    ),
}
_STORED: dict[str, dict[str, Any]] = {
    "conversation": {
        "model": "llama-3",
        "request": {
            "headers": [{"name": "X-Org", "value": "home"}],
            "sampling": {"temperature": 0.7, "top_p": 0.9},
        },
    },
    "ai_task_data": {
        "model": "qwen-2",
        "sampling": {"temperature": 0.2},
        "request": {"headers": [{"name": "X-Task", "value": "summary"}]},
    },
}


class _ModelSubentryFlow(ConfigSubentryFlow):
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is not None:
            return self.async_create_entry(title=user_input["model"], data=user_input)
        return self.async_show_form(step_id="user", data_schema=_FORMS[self.handler[1]])

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(), subentry, data=user_input
            )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _FORMS[subentry.subentry_type], subentry.data
            ),
        )


class _ServerFlow(ConfigFlow):
    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return dict.fromkeys(_FORMS, _ModelSubentryFlow)


@pytest.fixture
def server_entry(hass: HomeAssistant) -> Iterator[MockConfigEntry]:
    """An entry with one subentry of each type, holding the stored values."""
    mock_integration(hass, MockModule(_DOMAIN))
    mock_platform(hass, f"{_DOMAIN}.config_flow", None)
    entry = MockConfigEntry(
        domain=_DOMAIN,
        subentries_data=[
            ConfigSubentryData(
                data=data, subentry_type=kind, title=data["model"], unique_id=None
            )
            for kind, data in _STORED.items()
        ],
    )
    entry.add_to_hass(hass)
    with mock_config_flow(_DOMAIN, _ServerFlow):
        yield entry


def _subentry_id(entry: ConfigEntry, subentry_type: str) -> str:
    return next(
        s.subentry_id
        for s in entry.subentries.values()
        if s.subentry_type == subentry_type
    )


async def _cores_reconfigure_form(
    hass: HomeAssistant, entry: ConfigEntry, subentry_type: str
) -> dict[str, Any]:
    manager = hass.config_entries.subentries
    step = await manager.async_init(
        (entry.entry_id, subentry_type),
        context={
            "source": "reconfigure",
            "subentry_id": _subentry_id(entry, subentry_type),
        },
    )
    formatted = await core_formatted_step(
        hass, step, _DOMAIN, subentry_type=subentry_type
    )
    manager.async_abort(step["flow_id"])
    return formatted


def _holds_the_reported_shape(step: dict[str, Any]) -> bool:
    """A section whose ``schema`` is a field list and an object selector
    with a ``fields`` mapping: what the tools crashed on."""
    sections = [f for f in step["fields"] if f.get("type") == "expandable"]
    inner = [f for s in sections for f in s["schema"]]
    objects = [
        f["selector"]["object"]
        for f in [*step["fields"], *inner]
        if "object" in (f.get("selector") or {})
    ]
    return bool(inner) and any(isinstance(o.get("fields"), dict) for o in objects)


@pytest.mark.parametrize("subentry_type", list(_FORMS))
async def test_reading_a_subentrys_reconfigure_form_returns_it_whole(
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    server_entry: MockConfigEntry,
    subentry_type: str,
) -> None:
    """ha_get_integration's preview of the form, as reported in #3304."""
    core = await _cores_reconfigure_form(hass, server_entry, subentry_type)
    assert _holds_the_reported_shape(core)

    read = await IntegrationTools(flow_step_client).ha_get_integration(
        entry_id=server_entry.entry_id,
        include_flow="subentry",
        subentry_type=subentry_type,
        subentry_id=_subentry_id(server_entry, subentry_type),
    )

    assert_is_cores_step(read["flow_preview"], core, same_flow=False)


@pytest.mark.parametrize("subentry_type", list(_FORMS))
async def test_a_subentrys_reconfigure_form_is_shown_whole_and_its_answer_saves(
    hass: HomeAssistant,
    flow_step_client: HomeAssistantClient,
    server_entry: MockConfigEntry,
    subentry_type: str,
) -> None:
    """ha_config_set_helper's update without config, as reported in #3304,
    then the answer: the values the caller leaves out stay as stored."""
    tools = HelperConfigTools(flow_step_client)
    target = {
        "helper_type": "config_subentry",
        "entry_id": server_entry.entry_id,
        "subentry_type": subentry_type,
        "subentry_id": _subentry_id(server_entry, subentry_type),
    }

    shown = await tools.ha_config_set_helper(**target, action="update")
    core = await core_view_of_open_flow(
        hass,
        hass.config_entries.subentries,
        shown["flow_id"],
        _DOMAIN,
        subentry_type=subentry_type,
    )
    assert _holds_the_reported_shape(core)
    assert_is_cores_step(shown["step"], core, same_flow=True)

    await tools.ha_config_set_helper(
        **target, action="update", flow_id=shown["flow_id"], config={"model": "phi-4"}
    )

    subentry = server_entry.subentries[target["subentry_id"]]
    assert subentry.data == {**_STORED[subentry_type], "model": "phi-4"}
