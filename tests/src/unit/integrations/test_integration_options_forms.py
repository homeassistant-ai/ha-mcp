"""Stored options read against the forms Core declares for them.

Core's schema-based flows declare their forms, so ``ha_get_integration`` reads
which options are passwords, and the options form itself, without starting a
flow. ``declared_form`` is a test integration whose forms mark passwords, which
those of Core's schema-based helpers do not.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast

import probatio
import pytest
from homeassistant import loader
from homeassistant.config_entries import ConfigEntryDisabler, OptionsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers.schema_config_entry_flow import (
    SchemaConfigFlowHandler,
    SchemaFlowFormStep,
)
from homeassistant.helpers.selector import (
    ChooseSelector,
    ChooseSelectorConfig,
    NumberSelector,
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

from custom_components.ha_mcp_tools import flow_outline
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import REDACTED_SET
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._mock_flow_integration import answer_translations, options_only_config_flow

DECLARED = "declared_form"
_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_FORM = probatio.Schema(
    {
        probatio.Required("host"): TextSelector(),
        probatio.Required("password", default="pw-DEFAULT99"): _PASSWORD,
        probatio.Optional("advanced"): section(
            probatio.Schema(
                {
                    probatio.Optional("note"): TextSelector(),
                    probatio.Optional("token"): _PASSWORD,
                }
            )
        ),
        probatio.Optional("accounts"): ObjectSelector(
            ObjectSelectorConfig(
                multiple=True,
                fields={
                    "user": {"selector": TextSelector()},
                    "pin": {"selector": _PASSWORD},
                },
            )
        ),
        probatio.Optional("credential"): ChooseSelector(
            ChooseSelectorConfig(
                choices={
                    "secret": {"selector": _PASSWORD},
                    "number": {"selector": NumberSelector()},
                },
                translation_key="credential",
            )
        ),
    }
)


async def _computed_form(_: Any) -> probatio.Schema:
    return _FORM


async def _broken(*_: Any) -> Any:
    raise ValueError("a schema Core cannot serialize")


def _handler(
    *, config: Any = _FORM, options: Any = None
) -> type[SchemaConfigFlowHandler]:
    """A schema-based flow; ``options`` None declares no options flow."""

    config_steps = {"user": SchemaFlowFormStep(config)}
    options_steps = {"init": SchemaFlowFormStep(options)} if options else None

    class Handler(SchemaConfigFlowHandler):
        config_flow = config_steps
        options_flow = options_steps

        def async_config_entry_title(self, options: Any) -> str:
            return DECLARED

    return Handler


@pytest.fixture
async def client(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> HomeAssistantClient:
    monkeypatch.chdir(tmp_path)
    for domain in ("config", "logger"):
        assert await async_setup_component(hass, domain, {})
    for domain in ("threshold", "trend"):
        integration = await loader.async_get_integration(hass, domain)
        await integration.async_get_platform("config_flow")
    mock_integration(hass, MockModule("flow_not_loaded"))
    return component_core_client


@pytest.fixture
def declare(hass: HomeAssistant, client: HomeAssistantClient) -> Iterator[Any]:
    """Register ``declared_form`` with the given flow."""
    mock_integration(hass, MockModule(DECLARED))
    mock_platform(hass, f"{DECLARED}.config_flow", None)
    answer_translations(hass)
    with ExitStack() as flows:
        yield lambda **forms: flows.enter_context(
            mock_config_flow(DECLARED, _handler(**forms))
        )


def _add(
    hass: HomeAssistant, domain: str, options: dict[str, Any], **kwargs: Any
) -> MockConfigEntry:
    entry = MockConfigEntry(domain=domain, title=domain, options=options, **kwargs)
    entry.add_to_hass(hass)
    return entry


async def _get(client: HomeAssistantClient, **kwargs: Any) -> dict[str, Any]:
    return cast(
        "dict[str, Any]", await IntegrationTools(client).ha_get_integration(**kwargs)
    )


async def _read(
    client: HomeAssistantClient, entry: MockConfigEntry, single: bool
) -> tuple[dict[str, Any], list[str]]:
    """The options and the warnings of a single or a list read."""
    if single:
        resp = await _get(client, entry_id=entry.entry_id)
        return resp["entry"]["options"], resp.get("warnings", [])
    resp = await _get(client, include_options=True)
    return resp["entries"][0]["options"], resp.get("warnings", [])


both_reads = pytest.mark.parametrize("single", [True, False], ids=["single", "list"])

_THRESHOLD = {
    "name": "Cold",
    "entity_id": "sensor.outside",
    "upper": 5.0,
    "hysteresis": 0.5,
}


@both_reads
async def test_a_helper_without_a_password_field_shows_every_option(
    hass: HomeAssistant, client: HomeAssistantClient, redact_on: None, single: bool
) -> None:
    entry = _add(hass, "threshold", _THRESHOLD)

    options, warnings = await _read(client, entry, single)

    assert options == _THRESHOLD
    assert warnings == []
    assert not hass.config_entries.options.async_progress()


@both_reads
@pytest.mark.parametrize("with_options_flow", [True, False])
async def test_only_the_fields_a_declared_form_marks_are_redacted(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    declare: Any,
    redact_on: None,
    single: bool,
    with_options_flow: bool,
) -> None:
    """Also without an options flow: the config form stored the options."""
    declare(options=_FORM if with_options_flow else None)
    entry = _add(
        hass,
        DECLARED,
        {
            "host": "1.2.3.4",
            "password": "pw-STORED1",
            "advanced": {"note": "attic", "token": "tok-STORED2"},
            "accounts": [{"user": "ada", "pin": "pin-STORED3"}],
            "credential": "cred-STORED4",
            "kind": "set by the integration",
        },
    )

    options, warnings = await _read(client, entry, single)

    assert options == {
        "host": "1.2.3.4",
        "password": REDACTED_SET,
        "advanced": {"note": "attic", "token": REDACTED_SET},
        "accounts": [{"user": "ada", "pin": REDACTED_SET}],
        "credential": REDACTED_SET,
        "kind": "set by the integration",
    }
    assert warnings == []


@both_reads
async def test_a_password_only_the_options_form_marks_is_redacted(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    declare: Any,
    redact_on: None,
    single: bool,
) -> None:
    host_only = probatio.Schema({probatio.Required("host"): TextSelector()})
    declare(config=host_only, options=_FORM)
    entry = _add(hass, DECLARED, {"host": "1.2.3.4", "password": "pw-STORED1"})

    options, _ = await _read(client, entry, single)

    assert options == {"host": "1.2.3.4", "password": REDACTED_SET}


async def test_a_sections_password_stored_flat_is_redacted(
    hass: HomeAssistant, client: HomeAssistantClient, declare: Any, redact_on: None
) -> None:
    declare(options=_FORM)
    entry = _add(hass, DECLARED, {"token": "tok-STORED2"})

    options, _ = await _read(client, entry, True)

    assert options == {"token": REDACTED_SET}


@both_reads
async def test_a_key_only_a_form_built_later_could_mark_is_withheld(
    hass: HomeAssistant, client: HomeAssistantClient, redact_on: None, single: bool
) -> None:
    """Trend declares ``name`` and ``entity_id``; Core builds the form with the
    rest while the flow runs."""
    named = {"name": "Rising", "entity_id": "sensor.a"}
    entry = _add(hass, "trend", {**named, "min_samples": 2, "extra": {"token": "x"}})

    options, warnings = await _read(client, entry, single)

    assert options == {**named, "min_samples": REDACTED_SET, "extra": REDACTED_SET}
    (warning,) = warnings
    assert "state loaded that has an options flow, ha_set_integration" in warning
    assert ("1 entry" in warning) is not single


async def test_options_the_declared_forms_all_name_need_no_warning(
    hass: HomeAssistant, client: HomeAssistantClient, redact_on: None
) -> None:
    named = {"name": "Rising", "entity_id": "sensor.a"}
    entry = _add(hass, "trend", named)

    assert await _read(client, entry, True) == (named, [])


async def test_a_list_warns_of_the_entries_on_its_page_only(
    hass: HomeAssistant, client: HomeAssistantClient, redact_on: None
) -> None:
    for name in ("Rising", "Falling"):
        _add(hass, "trend", {"name": name, "min_samples": 2})

    resp = await _get(client, include_options=True, limit=1)

    (warning,) = resp["warnings"]
    assert "1 entry" in warning


async def test_a_config_form_built_later_withholds_without_an_options_flow(
    hass: HomeAssistant, client: HomeAssistantClient, declare: Any, redact_on: None
) -> None:
    declare(config=_computed_form)
    entry = _add(hass, DECLARED, {"password": "pw-STORED1"})

    options, warnings = await _read(client, entry, True)

    assert options == {"password": REDACTED_SET}
    assert "may be passwords" in warnings[0]


@both_reads
@pytest.mark.parametrize(
    "fallback",
    [
        False,
        pytest.param(True, marks=pytest.mark.legacy_component_fallback),
    ],
)
@pytest.mark.parametrize("with_options_flow", [True, False])
async def test_a_form_that_cannot_be_read_withholds_the_options_not_the_entry(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    declare: Any,
    redact_on: None,
    monkeypatch: pytest.MonkeyPatch,
    single: bool,
    with_options_flow: bool,
    fallback: bool,
) -> None:
    """``legacy_component_fallback`` turns the failed command into no answer,
    which is not an integration without password fields."""
    monkeypatch.setattr(flow_outline, "format_form", _broken)
    declare(options=_FORM if with_options_flow else None)
    entry = _add(hass, DECLARED, {"host": "1.2.3.4"})

    options, warnings = await _read(client, entry, single)

    assert options == {"host": REDACTED_SET}
    (warning,) = warnings
    assert DECLARED in warning
    assert "not read" in warning


@both_reads
async def test_a_disabled_entrys_warning_says_to_enable_it(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    redact_on: None,
    single: bool,
) -> None:
    """Core refuses its options flow, so the warning must not point there."""
    entry = _add(
        hass, "flow_not_loaded", {"host": "h"}, disabled_by=ConfigEntryDisabler.USER
    )

    options, warnings = await _read(client, entry, single)

    assert options == {"host": REDACTED_SET}
    (warning,) = warnings
    assert "config_flow_loaded" in warning
    assert "enable" in warning
    assert "ha_set_integration" not in warning


@both_reads
async def test_an_entry_without_options_is_not_counted_as_withheld(
    hass: HomeAssistant, client: HomeAssistantClient, redact_on: None, single: bool
) -> None:
    entry = _add(hass, "flow_not_loaded", {}, disabled_by=ConfigEntryDisabler.USER)

    assert await _read(client, entry, single) == ({}, [])


# --- include_options_form ----------------------------------------------------------


async def test_the_declared_options_form_is_read_without_starting_a_flow(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    entry = _add(hass, "threshold", _THRESHOLD)

    resp = await _get(client, entry_id=entry.entry_id, include_options_form=True)

    (step,) = resp["options_form"]
    fields = {field["name"]: field for field in step["data_schema"]}
    assert set(fields) == {"hysteresis", "lower", "upper", "entity_id"}
    assert "entity" in fields["entity_id"]["selector"]
    assert fields["entity_id"]["label"] == "Input sensor"
    assert not hass.config_entries.options.async_progress()


async def test_a_form_core_builds_later_is_marked(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    entry = _add(hass, "trend", {"name": "Rising", "entity_id": "sensor.a"})

    resp = await _get(client, entry_id=entry.entry_id, include_options_form=True)

    (step,) = resp["options_form"]
    assert step["fields_depend_on_answers"] is True
    assert "data_schema" not in step


async def test_the_options_form_shows_no_secret_default(
    hass: HomeAssistant, client: HomeAssistantClient, declare: Any, redact_on: None
) -> None:
    declare(options=_FORM)
    entry = _add(hass, DECLARED, {})

    resp = await _get(client, entry_id=entry.entry_id, include_options_form=True)

    assert "pw-DEFAULT99" not in str(resp["options_form"])


@pytest.mark.parametrize(
    ("domain", "reason"),
    [("flow_not_loaded", "config_flow_loaded"), (DECLARED, "no options flow")],
)
async def test_a_missing_options_form_is_explained(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    declare: Any,
    domain: str,
    reason: str,
) -> None:
    declare(options=None)
    entry = _add(hass, domain, {})

    resp = await _get(client, entry_id=entry.entry_id, include_options_form=True)

    assert "options_form" not in resp
    assert any("options_form" in w and reason in w for w in resp["warnings"])


async def test_an_options_form_only_the_flow_shows_is_explained(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    mock_integration(hass, MockModule(DECLARED))
    mock_platform(hass, f"{DECLARED}.config_flow", None)
    with mock_config_flow(DECLARED, options_only_config_flow(OptionsFlow)):
        entry = _add(hass, DECLARED, {})
        resp = await _get(client, entry_id=entry.entry_id, include_options_form=True)

    assert "options_form" not in resp
    (warning,) = resp["warnings"]
    assert "cannot be read without starting the options flow" in warning
    assert "ha_set_integration(entry_id=...)" in warning


@pytest.mark.legacy_component_fallback
async def test_an_options_form_lost_under_the_fallback_is_no_missing_declaration(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    declare: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(flow_outline, "format_form", _broken)
    declare(options=_FORM)
    entry = _add(hass, DECLARED, {})

    resp = await _get(client, entry_id=entry.entry_id, include_options_form=True)

    assert "options_form" not in resp
    (warning,) = resp["warnings"]
    assert "flow_outline failed" in warning


async def test_without_the_component_the_options_form_names_it(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's row says ``supports_options: false`` for a flow not loaded, too."""
    for domain in ("config", "logger"):
        assert await async_setup_component(hass, domain, {})
    mock_integration(hass, MockModule("flow_not_loaded"))
    entry = _add(hass, "flow_not_loaded", {})

    resp = await _get(core_client, entry_id=entry.entry_id, include_options_form=True)

    (warning,) = [w for w in resp["warnings"] if "options_form" in w]
    assert "ha_mcp_tools" in warning
    assert "no options flow" not in warning
