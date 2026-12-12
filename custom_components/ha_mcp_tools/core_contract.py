"""Describe and validate selected Core commands, describe the registered
WebSocket commands, and list the tools of Core's LLM APIs.

The registry is the authority: this bridge holds no copies of Core validators.
It never dispatches a command or calls a tool. Writes still use Core's
authenticated endpoints.
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
from functools import partial
from typing import TYPE_CHECKING, Any

from probatio import UNSUPPORTED, to_json_schema

from .helper_collections import _INVALID_ERRORS

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
COMMAND = "ha_mcp_tools/core_contract"
CAPABILITY = "core_contract"
INTEGRATION_COMMAND = "ha_mcp_tools/integration_commands"
INTEGRATION_CAPABILITY = "integration_commands"
# integration_commands lists every registered command when no domain is given.
ALL_COMMANDS_CAPABILITY = "integration_commands_all"
LLM_TOOLS_COMMAND = "ha_mcp_tools/llm_tools"
LLM_TOOLS_CAPABILITY = "llm_tools"
# This is a bridge permission boundary, not a copy of the commands' fields.
COMMANDS = (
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
    if command not in COMMANDS:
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


def _core_serializer(node: Any, *, strict: bool = False) -> Any:
    """Describe Core's opaque discriminated unions from their live schema objects.

    cv.key_value_schemas closes over its alternatives instead of publishing a
    serializer. This adapter only reveals those objects; it never validates or
    supplies a list of source types/fields. Unknown wrappers remain unsupported.
    """
    if (
        not inspect.isfunction(node)
        or node.__module__ != "homeassistant.helpers.config_validation"
    ):
        return UNSUPPORTED
    if node.__qualname__ != "key_value_schemas.<locals>.key_value_validator":
        return UNSUPPORTED
    closure = inspect.getclosurevars(node).nonlocals
    alternatives = closure.get("value_schemas")
    if not isinstance(alternatives, dict) or closure.get("default_schema") is not None:
        return UNSUPPORTED
    return {
        "anyOf": [
            to_json_schema(
                schema,
                strict=strict,
                custom_serializer=partial(_core_serializer, strict=strict),
            )
            for schema in alternatives.values()
        ]
    }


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


def _describe(schema: Any, serializer: Any = None) -> dict[str, Any]:
    """``serializer`` is an LLM API's own, tried before Core's adapter."""

    def described(node: Any, *, strict: bool = False) -> Any:
        if serializer is not None:
            own = serializer(node)
            if own is not UNSUPPORTED:
                return own
        return _core_serializer(node, strict=strict)

    result: dict[str, Any] = {}
    try:
        try:
            result["schema"] = to_json_schema(
                schema,
                strict=True,
                custom_serializer=partial(described, strict=True),
            )
            result["description_complete"] = True
        except Exception:
            _LOGGER.debug("Core contract needs lossy serialization", exc_info=True)
            result["schema"] = to_json_schema(schema, custom_serializer=described)
            result["description_complete"] = False
    except Exception:
        _LOGGER.debug("Core contract cannot be serialized", exc_info=True)
        result["description_complete"] = False
    if not result["description_complete"]:
        result["warnings"] = [
            "Some Core validators cannot be described. Validation still uses the complete registered schema."
        ]
    return result


def integration_commands(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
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


async def _llm_apis(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Build an instance of each LLM API but ha-mcp's own; no tool is called.

    Each instance is built for a ``conversation`` assistant with no device or
    agent, for the admin who sent the command.
    """
    from homeassistant.helpers import llm

    from .const import DOMAIN

    llm_context = llm.LLMContext(
        platform=DOMAIN,
        context=msg["ha_mcp_context"],
        language=hass.config.language,
        assistant="conversation",
        device_id=None,
    )
    apis = []
    for api in llm.async_get_apis(hass):
        if api.id.startswith(f"{DOMAIN}-"):
            continue
        row: dict[str, Any] = {"id": api.id, "name": api.name}
        try:
            instance = await llm.async_get_authorized_api_instance(api, llm_context)
            row["tools"] = [
                {
                    "name": tool.name,
                    "title": tool.title,
                    "description": tool.description,
                    "integration": tool.integration,
                    "annotations": dataclasses.asdict(tool.annotations),
                    **_describe(tool.parameters, instance.custom_serializer),
                }
                for tool in instance.tools
            ]
        except Exception as err:
            # Another integration's code: its failure is this API's row, not the listing's.
            _LOGGER.warning("LLM API %s cannot be listed", api.id, exc_info=True)
            row["error"] = f"{type(err).__name__}: {err}"
        apis.append(row)
    return {"result": {"status": "available", "apis": apis}}


def _defaults() -> dict[str, Any]:
    from homeassistant.components.energy.data import EnergyManager

    return dict(EnergyManager.default_preferences())


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """Register on the shared admin-gated surface for both component entries."""

    def execute(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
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

    async def units_prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        return {"result": await statistics_metadata(hass, msg)}

    def prepared_result(
        hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
    ) -> dict[str, Any]:
        return result

    return [
        (
            {
                vol.Required("type"): COMMAND,
                vol.Required("command"): vol.In(COMMANDS),
                vol.Optional("payload"): dict,
            },
            execute,
            None,
        ),
        (
            {
                vol.Required("type"): INTEGRATION_COMMAND,
                vol.Optional("domain"): str,
            },
            integration_commands,
            None,
        ),
        ({vol.Required("type"): LLM_TOOLS_COMMAND}, prepared_result, _llm_apis),
        (
            {
                vol.Required("type"): "ha_mcp_tools/statistics_units",
                vol.Required("statistic_ids"): vol.All([str], vol.Length(min=1)),
                vol.Required("units"): dict,
            },
            prepared_result,
            units_prep,
        ),
    ]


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
