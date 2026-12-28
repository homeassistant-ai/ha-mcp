"""An integration whose options flow Core runs, for the redaction tests.

``FORM``'s options flow shows the stored options on a form that marks its
secrets with a password text selector (also with ``multiple``, inside a section
and as a field of an object, itself a field or a choice) or a ``probatio.Secret`` key.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import probatio
import pytest
from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    ChooseSelector,
    ChooseSelectorConfig,
    ObjectSelector,
    ObjectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from ha_mcp.client.rest_client import HomeAssistantClient

from .._mock_flow_integration import answer_translations, options_only_config_flow

FORM = "redact_form"

PIN_DEFAULT = "pin-DEFAULT99"
SECTION_DEFAULT = "tok-DEFAULT98"
OBJECT_DEFAULT = "pin-DEFAULT97"
CHOICE_DEFAULT = "pin-DEFAULT96"
SECRET_DEFAULTS = {PIN_DEFAULT, SECTION_DEFAULT, OBJECT_DEFAULT, CHOICE_DEFAULT}


def _text(kind: TextSelectorType, *, multiple: bool = False) -> TextSelector:
    return TextSelector(TextSelectorConfig(type=kind, multiple=multiple))


FIELDS = probatio.Schema(
    {
        probatio.Optional("name"): TextSelector(),
        probatio.Optional("contact"): _text(TextSelectorType.EMAIL),
        probatio.Optional("api_key"): _text(TextSelectorType.PASSWORD),
        probatio.Optional(probatio.Secret("password")): str,
        probatio.Optional("pin_code", default=PIN_DEFAULT): _text(
            TextSelectorType.PASSWORD
        ),
        probatio.Optional("tokens"): _text(TextSelectorType.PASSWORD, multiple=True),
        probatio.Optional(
            "advanced", default={"inner_token": SECTION_DEFAULT}
        ): section(
            probatio.Schema(
                {probatio.Optional("inner_token"): _text(TextSelectorType.PASSWORD)}
            )
        ),
        probatio.Optional("accounts"): ObjectSelector(
            ObjectSelectorConfig(
                multiple=True,
                fields={
                    "user": {"selector": TextSelector()},
                    "pin": {
                        "selector": _text(TextSelectorType.PASSWORD),
                        "default": OBJECT_DEFAULT,
                    },
                },
            )
        ),
        probatio.Optional("login"): ChooseSelector(
            ChooseSelectorConfig(
                choices={
                    "account": {
                        "selector": ObjectSelector(
                            ObjectSelectorConfig(
                                fields={
                                    "pin": {
                                        "selector": _text(TextSelectorType.PASSWORD),
                                        "default": CHOICE_DEFAULT,
                                    }
                                }
                            )
                        )
                    },
                    "none": {"selector": TextSelector()},
                },
                translation_key="login",
            )
        ),
    }
)

#: What a ``FORM`` entry stores; every value but ``name`` and ``user`` is a secret.
STORED: dict[str, Any] = {
    "name": "Kitchen hub",
    "api_key": "sk-LIVEFLOWSECRET",
    "password": "stored-device-password",
    "tokens": ["tok-AAA111", ""],
    "advanced": {"inner_token": "tok-INNERSECRET"},
    "accounts": [{"user": "ada", "pin": "pin-ACCOUNT1"}],
}
STORED_SECRETS = {
    "sk-LIVEFLOWSECRET",
    "stored-device-password",
    "tok-AAA111",
    "tok-INNERSECRET",
    "pin-ACCOUNT1",
}


class _FormOptions(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                FIELDS, self.config_entry.options
            ),
        )


@pytest.fixture
async def redaction_core(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """The integration and its flow, Core's config API, log levels and flow
    strings."""
    monkeypatch.chdir(tmp_path)
    mock_integration(
        hass, MockModule(FORM, async_setup_entry=AsyncMock(return_value=None))
    )
    mock_platform(hass, f"{FORM}.config_flow", None)
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "logger", {})
    answer_translations(hass)
    with mock_config_flow(FORM, options_only_config_flow(_FormOptions)):
        yield


def add_entry(hass: HomeAssistant) -> MockConfigEntry:
    """A ``FORM`` entry storing ``STORED``."""
    entry = MockConfigEntry(domain=FORM, title="Hub", options=STORED)
    entry.add_to_hass(hass)
    return entry


async def options_form(
    client: HomeAssistantClient, entry: MockConfigEntry
) -> dict[str, Any]:
    """The entry's options form as Core serializes it; the flow is closed."""
    step: dict[str, Any] = await client.start_options_flow(entry.entry_id)
    await client.abort_options_flow(step["flow_id"])
    return step


def field_named(fields: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(field for field in fields if field.get("name") == name)
