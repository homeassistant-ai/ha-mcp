"""Options-flow forms under redact_secrets, as Core serializes them (#2157).

Core shows the stored options in the form's ``suggested_value``s, and only
the form marks which fields are secret. The forms are test integrations'
options flows, run by Core and read through the server's own client, as
``ha_set_integration`` and, without the component, ``ha_search`` read them.
"""

from __future__ import annotations

import json
from typing import Any, cast

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings
from ha_mcp.redaction import (
    REDACTED_EMPTY,
    REDACTED_SET,
    is_password_flow_field,
    known_secret_values,
    redact_flow_schema,
)
from ha_mcp.tools.integration_entry_detail import fetch_entry_options_with_status
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._redaction_registry import clean_registry as clean_registry
from .._tool_errors import error_body
from ._redaction_forms_core import (
    PIN_DEFAULT,
    SECRET_DEFAULTS,
    STORED_SECRETS,
    add_entry,
    field_named,
    options_form,
)
from ._redaction_forms_core import redaction_core as redaction_core


@pytest.fixture
def redact_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_global_settings(), "redact_secrets", False)


@pytest.fixture
async def client(
    redaction_core: None, core_client: HomeAssistantClient
) -> HomeAssistantClient:
    return core_client


@pytest.fixture
async def form(hass: HomeAssistant, client: HomeAssistantClient) -> list[Any]:
    """The fields of a stored entry's options form, as Core serializes them."""
    step = await options_form(client, add_entry(hass))
    return cast("list[Any]", step["data_schema"])


def _inner(fields: list[Any], section: str, name: str) -> dict[str, Any]:
    return field_named(field_named(fields, section)["schema"], name)


# --- which fields a form marks as secret ---------------------------------------------


@pytest.mark.parametrize(
    ("name", "secret"),
    [("api_key", True), ("password", True), ("name", False), ("contact", False)],
    ids=["password-selector", "core-secret-key", "plain-text", "email-text"],
)
async def test_a_field_is_secret_by_its_password_selector_or_cores_secret_flag(
    form: list[Any], name: str, secret: bool
) -> None:
    assert is_password_flow_field(field_named(form, name)) is secret


# --- the form handed back to a caller --------------------------------------------------


async def test_a_redacted_form_shows_no_stored_secret_or_secret_default(
    form: list[Any],
) -> None:
    out = redact_flow_schema(form)

    shown = {
        name: field_named(out, name)["description"]["suggested_value"]
        for name in ("api_key", "password", "tokens", "accounts")
    }
    assert shown == {
        "api_key": REDACTED_SET,
        "password": REDACTED_SET,
        "tokens": [REDACTED_SET, REDACTED_EMPTY],
        "accounts": [{"user": "ada", "pin": REDACTED_SET}],
    }
    assert field_named(out, "pin_code")["default"] == REDACTED_SET
    inner = _inner(out, "advanced", "inner_token")
    assert inner["description"]["suggested_value"] == REDACTED_SET
    shown_text = json.dumps(out)
    assert not [s for s in STORED_SECRETS | SECRET_DEFAULTS if s in shown_text]


async def test_a_redacted_form_keeps_ordinary_values_and_the_original_form(
    form: list[Any],
) -> None:
    before = json.dumps(form, sort_keys=True)

    out = redact_flow_schema(form)

    assert field_named(out, "name")["description"]["suggested_value"] == "Kitchen hub"
    assert json.dumps(form, sort_keys=True) == before


async def test_the_secrets_a_form_showed_are_scrubbed_from_every_later_response(
    form: list[Any],
) -> None:
    redact_flow_schema(form)

    assert set(known_secret_values()) >= STORED_SECRETS | SECRET_DEFAULTS


# --- options read from the form, without the component ---------------------------------


async def test_options_read_from_the_form_hide_the_secret_fields(
    hass: HomeAssistant, client: HomeAssistantClient, redact_on: None
) -> None:
    entry = add_entry(hass)

    options, _ = await fetch_entry_options_with_status(client, entry.entry_id)

    assert options == {
        "name": "Kitchen hub",
        "api_key": REDACTED_SET,
        "password": REDACTED_SET,
        "pin_code": REDACTED_SET,
        "tokens": [REDACTED_SET, REDACTED_EMPTY],
        "inner_token": REDACTED_SET,
        "accounts": [{"user": "ada", "pin": REDACTED_SET}],
    }
    assert {*STORED_SECRETS, PIN_DEFAULT} <= set(known_secret_values())


async def test_with_redaction_off_options_read_from_the_form_are_the_stored_values(
    hass: HomeAssistant, client: HomeAssistantClient, redact_off: None
) -> None:
    entry = add_entry(hass)

    options, _ = await fetch_entry_options_with_status(client, entry.entry_id)

    assert (options["api_key"], options["pin_code"]) == (
        "sk-LIVEFLOWSECRET",
        PIN_DEFAULT,
    )
    assert known_secret_values() == ()


# --- a rejected options submit -----------------------------------------------------


async def test_a_rejected_options_submit_is_cores_refusal_without_a_stored_secret(
    hass: HomeAssistant, client: HomeAssistantClient, redact_on: None
) -> None:
    """Core refuses a value of the wrong type; its refusal comes back, and
    nothing in it carries the secret the options form shows."""
    entry = add_entry(hass)

    with pytest.raises(ToolError) as exc_info:
        await IntegrationTools(client).ha_set_integration(
            entry_id=entry.entry_id, config={"name": 12345}
        )

    body = error_body(exc_info)
    assert body["core_error"]
    assert "sk-LIVEFLOWSECRET" not in json.dumps(body)
