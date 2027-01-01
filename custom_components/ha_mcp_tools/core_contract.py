"""Describe and validate selected Core commands, describe the registered
WebSocket commands, and list the tools of Core's LLM APIs.

The registry is the authority: this bridge holds no copies of Core validators.
It never dispatches a command or calls a tool. Writes still use Core's
authenticated endpoints.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from probatio import SchemaError, to_json_schema, to_openapi

from .component_command import ComponentCommand
from .helper_collections import _INVALID_ERRORS

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import llm

_LOGGER = logging.getLogger(__name__)
# This is a bridge permission boundary, not a copy of the commands' fields.
ALLOWED_COMMANDS = (
    "energy/save_prefs",
    "history/history_during_period",
    "recorder/statistics_during_period",
    "recorder/statistic_during_period",
    "recorder/list_statistic_ids",
    "recorder/validate_statistics",
    "recorder/update_statistics_issues",
    "recorder/clear_statistics",
    "recorder/update_statistics_metadata",
    "recorder/change_statistics_unit",
    "recorder/adjust_sum_statistics",
    "recorder/import_statistics",
    "logger/log_level",
)


def _entry_schema(command: str, entry: Any) -> Any:
    """The request schema of ``command``'s registry ``entry``, None if absent."""
    if not entry:
        return None
    if entry[1] is False:
        # Core registers a command without fields as False and refuses any field.
        from homeassistant.components.websocket_api.messages import (
            BASE_COMMAND_MESSAGE_SCHEMA,
        )

        return BASE_COMMAND_MESSAGE_SCHEMA.extend({"type": command})
    return entry[1]


def _schema(hass: HomeAssistant, command: str) -> Any:
    if command not in ALLOWED_COMMANDS:
        raise ValueError("Unsupported Core contract")
    return _entry_schema(command, (hass.data.get("websocket_api") or {}).get(command))


def validate_request(
    hass: HomeAssistant, command: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Call the exact installed validator, including its defaults and coercions."""
    if {"id", "type"} & payload.keys():
        raise ValueError("id and type are reserved transport fields")
    schema = _schema(hass, command)
    if schema is None:
        return {"status": "unavailable", "reason": "Core command is not registered"}
    try:
        schema({**payload, "id": 1, "type": command})
    except _INVALID_ERRORS as err:
        return {
            "status": "validated",
            "valid": False,
            "errors": [
                {"path": list(getattr(issue, "path", [])), "message": str(issue)}
                for issue in (getattr(err, "errors", None) or [err])
            ],
        }
    return {"status": "validated", "valid": True, "errors": []}


def describe_contract(hass: HomeAssistant, command: str) -> dict[str, Any]:
    """Use Core's serializer; never present a lossy description as validation."""
    schema = _schema(hass, command)
    if schema is None:
        return {"status": "unavailable", "reason": "Core command is not registered"}
    described = {"status": "available", "command": command, **_describe(schema)}
    if command == "history/history_during_period":
        from homeassistant.components.recorder.history import NEED_ATTRIBUTE_DOMAINS

        # Core's own set: rows of these domains keep attributes in a minimal response.
        described["need_attribute_domains"] = sorted(NEED_ATTRIBUTE_DOMAINS)
    return described


def _undescribed_fields(schema: Any) -> list[str]:
    """The request fields probatio cannot describe without widening them."""
    # Core registers the fields alone, or first in an All of further checks.
    fields = getattr(schema, "validators", [schema])[0]
    fields = getattr(fields, "schema", fields)
    undescribed = []
    for key, validator in fields.items() if isinstance(fields, dict) else ():
        try:
            to_json_schema({key: validator}, strict=True)
        except SchemaError:
            undescribed.append(str(key))
    return undescribed


def _describe(schema: Any) -> dict[str, Any]:
    from homeassistant.helpers.llm import selector_serializer

    result: dict[str, Any] = {}
    try:
        try:
            # Without Core's serializer: it calls cv.entity_id a plain string.
            result["schema"] = to_json_schema(schema, strict=True)
            result["description_complete"] = True
        except Exception:
            _LOGGER.debug("Core contract needs lossy serialization", exc_info=True)
            result["schema"] = to_json_schema(
                schema, custom_serializer=selector_serializer
            )
            result["description_complete"] = False
            if fields := _undescribed_fields(schema):
                result["undescribed_fields"] = fields
    except Exception:
        _LOGGER.debug("Core contract cannot be serialized", exc_info=True)
        result["description_complete"] = False
    if not result["description_complete"]:
        result["warnings"] = [
            "Some Core validators cannot be described. Validation still uses the complete registered schema."
        ]
    return result


async def _integration_commands(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Describe the registered commands with their request schemas: a domain's
    own ``<domain>/`` commands, or every command when no domain is given."""
    domain = msg.get("domain")
    prefix = "" if domain is None else f"{domain}/"
    registered = hass.data.get("websocket_api") or {}
    return {
        "status": "available",
        "domain": domain,
        "commands": [
            {"command": name, **_describe(_entry_schema(name, entry))}
            for name, entry in sorted(registered.items())
            if name.startswith(prefix)
        ],
    }


async def _tools(instance: Any, only: str | None) -> list[Any]:
    """The instance's tools, or the one named ``only``."""
    from homeassistant.helpers import llm

    named = [tool for tool in instance.tools if only in (None, tool.name)]
    if not named and only is not None:
        # Core's own refusal of a name the API does not have; it runs no tool.
        await instance.async_call_tool(llm.ToolInput(tool_name=only, tool_args={}))
    return named


def tool_row(
    tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
) -> dict[str, Any]:
    """An LLM API's tool as Core describes it to a model."""
    return {
        "name": tool.name,
        "title": tool.title,
        "description": tool.description,
        "integration": tool.integration,
        "annotations": dataclasses.asdict(tool.annotations),
        # The rendering Core's own LLM integrations start from.
        "schema": to_openapi(
            tool.parameters,
            custom_serializer=custom_serializer,
            openapi_version="3.1.0",
        ),
    }


async def _llm_apis(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Build an instance of each LLM API but ha-mcp's own; no tool is called.

    ``api`` leaves only that API and adds the instructions it gives a model
    (``api_prompt``), and ``tool`` only that tool of it: an API or a tool Core
    does not know is Core's error. Without ``build`` the APIs are only named.
    A tool ``llm_tool_call`` refuses for everyone carries the reason (``refused``).
    """
    from homeassistant.helpers import llm

    from .core_tool import is_own_api, llm_context, manages_credentials

    context = llm_context(hass, msg["ha_mcp_context"])
    only = msg.get("api")
    names = {
        api.id: api.name for api in llm.async_get_apis(hass) if not is_own_api(api.id)
    }
    apis = []
    for api_id in names if only is None else [only] * (not is_own_api(only)):
        row: dict[str, Any] = {"id": api_id}
        if api_id in names:
            row["name"] = names[api_id]
        apis.append(row)
        if not msg["build"]:
            continue
        try:
            instance = await llm.async_get_api(hass, api_id, context)
            row["tools"] = [
                tool_row(tool, instance.custom_serializer)
                | ({"refused": "credentials"} if manages_credentials(tool) else {})
                for tool in await _tools(instance, msg.get("tool"))
            ]
            if only is not None:
                row["api_prompt"] = instance.api_prompt
        except Exception as err:
            # Another integration's code: its failure is this API's row, not the listing's.
            _LOGGER.warning("LLM API %s cannot be listed", api_id, exc_info=True)
            row["error"] = f"{type(err).__name__}: {err}"
    return {"status": "available", "apis": apis}


def _defaults() -> dict[str, Any]:
    from homeassistant.components.energy.data import EnergyManager

    return dict(EnergyManager.default_preferences())


async def _execute(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    command = msg["command"]
    if "payload" in msg:
        return validate_request(hass, command, msg["payload"])
    result = describe_contract(hass, command)
    if command == "energy/save_prefs":
        try:
            result["default_preferences"] = _defaults()
        except Exception:
            _LOGGER.debug("Energy defaults unavailable", exc_info=True)
    return result


async def statistics_metadata(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Resolve default and explicit output with Core's converter selection."""
    from homeassistant.components.recorder.statistics import (
        _get_statistic_to_display_unit_converter,
        _get_unit_converter,
        async_list_statistic_ids,
    )
    from homeassistant.components.recorder.websocket_api import UNIT_SCHEMA

    records = await async_list_statistic_ids(hass, set(msg["statistic_ids"]))
    units = UNIT_SCHEMA(msg["units"])
    for record in records:
        stored = record.get("statistics_unit_of_measurement")
        converter = _get_unit_converter(record.get("unit_class"), stored)
        display = record.get("display_unit_of_measurement")
        convert = _get_statistic_to_display_unit_converter(
            record.get("unit_class"), stored, display, units
        )
        record["output_unit_of_measurement"] = (
            units.get(converter.UNIT_CLASS, display)
            if convert and converter
            else stored
        )
        # The unit class to ask Core for that unit under, which the metadata's
        # own unit_class leaves out for some statistics.
        record["conversion_unit_class"] = converter.UNIT_CLASS if converter else None
    return {"records": records}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="core_contract",
        schema={
            vol.Required("command"): vol.In(ALLOWED_COMMANDS),
            vol.Optional("payload"): dict,
        },
        handler=_execute,
    ),
    ComponentCommand(
        name="integration_commands",
        schema={vol.Optional("domain"): str},
        handler=_integration_commands,
    ),
    ComponentCommand(
        name="llm_tools",
        schema={
            vol.Optional("api"): str,
            vol.Optional("tool"): str,
            vol.Optional("build", default=True): bool,
        },
        handler=_llm_apis,
    ),
    ComponentCommand(
        name="statistics_units",
        schema={
            vol.Required("statistic_ids"): vol.All([str], vol.Length(min=1)),
            vol.Required("units"): dict,
        },
        handler=statistics_metadata,
    ),
)
