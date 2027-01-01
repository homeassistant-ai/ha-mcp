"""Parameter parsing for ha_set_entity's list/dict arguments."""

import json
from typing import Any

from ..errors import ErrorCode, create_error_response, create_validation_error
from ..redaction import sentinel_option_keys
from .coercion import parse_json_param, parse_string_list_param
from .helpers import clearable_value, raise_tool_error


def _unique_entity_ids(entity_ids: list[str]) -> list[str]:
    """Each entity once, as the caller first spelled it: Core lowercases an
    entity_id, so ``light.a`` and ``LIGHT.A`` are one entity."""
    first: dict[str, str] = {}
    for eid in entity_ids:
        first.setdefault(eid.lower(), eid)
    return list(first.values())


def _parse_string_list_field(
    value: str | list[str] | None,
    field_name: str,
) -> list[str] | None:
    """Parse and validate a string-list field (aliases, labels, etc.)."""
    if value is not None:
        try:
            return parse_string_list_param(value, field_name)
        except ValueError as e:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"Invalid {field_name} parameter: {e}",
                )
            )
    return None


def _parse_aliases_param(
    aliases: str | list[str | None] | None,
) -> list[str | None] | None:
    """Parse aliases, keeping ``null`` entries.

    HA stores the entity's own (computed) name as a ``null`` entry in
    ``aliases`` (issue #2495); it must survive the round trip.
    """
    if aliases is None:
        return None
    parsed: Any = aliases
    if isinstance(aliases, str):
        try:
            parsed = json.loads(aliases)
        except (json.JSONDecodeError, RecursionError) as e:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"Invalid aliases parameter: Invalid JSON in aliases: {e}",
                )
            )
    if not isinstance(parsed, list) or not all(
        item is None or isinstance(item, str) for item in parsed
    ):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Invalid aliases parameter: aliases must be a JSON array of "
                "strings (null entries stand for the entity's own name)",
            )
        )
    return parsed


def _parse_categories_param(
    categories: dict[str, str | None] | None,
) -> dict[str, str | None] | None:
    """Parse and validate the categories parameter; a blank id clears its scope."""
    if categories is not None:
        try:
            parsed_cats = parse_json_param(categories, "categories")
        except ValueError as e:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"Invalid categories parameter: {e}",
                )
            )
        if not isinstance(parsed_cats, dict):
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "categories must be a dict mapping scope to category_id, "
                    'e.g. {"automation": "my_category_id"}',
                )
            )
        return {
            scope: clearable_value(value, f"categories[{scope!r}]")
            if isinstance(value, str)
            else value
            for scope, value in parsed_cats.items()
        }
    return None


def _parse_options_param(
    options: dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, Any]] | None:
    """Parse and validate the options parameter."""
    if options is not None:
        try:
            parsed_opts = parse_json_param(options, "options")
        except ValueError as e:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"Invalid options parameter: {e}",
                )
            )
        if not isinstance(parsed_opts, dict):
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"options must be a dict mapping domain to a sub-dict "
                    f"(got {type(parsed_opts).__name__}), "
                    'e.g. {"sensor": {"display_precision": 2}}',
                )
            )
        if not parsed_opts:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "options cannot be an empty dict — pass at least one "
                    'domain entry, e.g. {"sensor": {"display_precision": 2}}, '
                    "or omit the parameter entirely.",
                )
            )
        if placeholders := sentinel_option_keys(parsed_opts):
            raise_tool_error(
                create_validation_error(
                    "options carries redaction placeholders at: "
                    + ", ".join(placeholders)
                    + ". Home Assistant would store them over the real values. "
                    "Leave out each domain entry that carries one: ha_set_entity "
                    "updates only the domains that options names.",
                    parameter="options",
                )
            )
        # The settings dialog sends a code as text. Core stores a number as given,
        # and a call without a code of its own then fails on it.
        for values in parsed_opts.values():
            if type(values.get("default_code")) is int:
                values["default_code"] = str(values["default_code"])
        return parsed_opts
    return None


def _parse_expose_to_param(
    value: dict[str, bool] | None, param: str = "expose_to"
) -> dict[str, bool] | None:
    """Parse and validate an assistant -> bool parameter named ``param``."""
    if value is not None:
        try:
            parsed = parse_json_param(value, param)
        except ValueError as e:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    str(e),
                )
            )
        if not isinstance(parsed, dict):
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"{param} must be a dict mapping assistant IDs to booleans, "
                    'e.g. {"conversation": true, "cloud.alexa": false}',
                )
            )
        # Values are already bool (enforced by the dict[str, bool] annotation)
        return parsed
    return None
