"""How ha_set_entity checks, writes and reads back per-domain entity options."""

import json
from typing import Any

from .._vendor.fastmcp.exceptions import ToolError
from ..client.exceptions import (
    NO_ANSWER_ERRORS,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantError,
)
from ..errors import ErrorCode, create_entity_not_found_error, create_error_response
from ..redaction_configs import default_code_redacted
from .component_api import (
    ask_component,
    core_tool_answer,
    write_through_component,
)
from .core_refusals import failure_warning, raise_entity_refusal
from .helpers import (
    exception_to_structured_error,
    raise_tool_error,
    tool_error_from_response,
)


async def check_options(
    client: Any, entity_id: str, options: dict[str, dict[str, Any]] | None
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    """Refuse an option or value the UI's entity settings do not offer, which the
    component reads from the installed frontend. Returns the options it did not
    judge, what to save per domain (those given, with the component beside the
    ones stored) and what the entity says against one the UI stores. A sensor's
    are left to :func:`write_sensor_options`."""
    rest: dict[str, dict[str, Any]] = {}
    save: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for domain, values in (options or {}).items():
        verdict = domain != "sensor" and await ask_component(
            client,
            "ui_option_check",
            entity_id=entity_id,
            domain=domain,
            options=values,
        )
        if verdict and verdict["refusal"]:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    verdict["refusal"],
                    context={"entity_id": entity_id, "options": {domain: values}},
                )
            )
        if verdict and verdict["warning"]:
            warnings.append(verdict["warning"])
        checked = verdict["checked"] if verdict else []
        save[domain] = verdict["save"] if verdict else values
        if left := {key: v for key, v in values.items() if key not in checked}:
            rest[domain] = left
    return rest, save, warnings


async def write_sensor_options(
    client: Any,
    entity_id: str,
    options: dict[str, dict[str, Any]] | None,
    updates_made: list[str],
    written: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """The sensor options Core's own settings tool wrote, which the component
    calls, and the registry entry then; what that tool refuses raises before
    it writes anything, naming the options ``written`` before it. Both empty
    when there are none, or no component to call it."""
    sensor = (options or {}).get("sensor")
    if not sensor:
        return {}, {}
    try:
        return await _write_sensor_options(client, entity_id, sensor, updates_made)
    except ToolError as refused:
        if not written:
            raise
        saved = {"partial": True, "options_succeeded": written}
        raise tool_error_from_response(json.loads(str(refused)) | saved) from refused


async def _write_sensor_options(
    client: Any, entity_id: str, sensor: dict[str, Any], updates_made: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    reply = await write_through_component(
        client,
        "sensor_options",
        {"entity_id": entity_id, "options_domain": "sensor"},
        entity_id=entity_id,
        options=sensor,
    )
    if reply is None:
        return {}, {}
    if not reply["registered"]:
        details = reply["error"].get("error_text")
        raise_tool_error(create_entity_not_found_error(entity_id, details=details))
    core_tool_answer(reply)
    updates_made.append(f"options[sensor]={sensor}")
    return {"sensor": sensor}, reply["entity_entry"]


async def read_options_back(
    client: Any,
    entity_id: str,
    options: dict[str, dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    """What the entity's state says of stored options: ``options_not_applied``
    with what it shows instead, and ``options_not_checked`` for those it does
    not show.

    ``config/entity_registry/update`` stores any option, and the entity decides
    whether it can use one, such as a unit it cannot convert to. A state Core
    restored for an entity that is not loaded still shows the old options, so it
    counts as showing none. A state that cannot be read, or that a disabled
    entity does not have, is a warning beside ``warnings``: the options are stored.
    """
    result: dict[str, Any] = {"warnings": warnings} if warnings else {}
    if not options:
        return result
    try:
        shown = (await client.get_entity_state(entity_id))["attributes"]
    except HomeAssistantError as unread:
        what = "The options were stored, but reading what the entity shows failed"
        return {"warnings": [*warnings, failure_warning(what, unread)]}
    if shown.get("restored"):
        shown = {}
    for domain, values in options.items():
        given = {key: value for key, value in values.items() if value is not None}
        if ignored := {
            k: shown[k] for k in given if shown.get(k, given[k]) != given[k]
        }:
            result.setdefault("options_not_applied", {})[domain] = ignored
        if unseen := [key for key in given if key not in shown]:
            result.setdefault("options_not_checked", {})[domain] = unseen
    return result


async def apply_options_updates(
    client: Any,
    entity_id: str,
    parsed_options: dict[str, dict[str, Any]] | None,
    entity_entry: dict[str, Any],
    has_registry_updates: bool,
    updates_made: list[str],
    include_entity_entry: bool,
    save: dict[str, dict[str, Any]],
    written: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Apply per-domain options updates. Returns (entity_entry, options_succeeded).

    ``save`` holds what is stored for each domain (:func:`check_options`), and
    ``written`` the options already saved (:func:`write_sensor_options`).

    Per-domain options updates: HA's WS schema requires `options_domain`
    and `options` to be sent paired one domain per call (the API takes a
    single domain's sub-dict). An agent-supplied {domain: {...}, ...} is
    therefore split into one registry update per domain.
    """
    options_succeeded = dict(written)

    for opts_domain, opts_sub in (parsed_options or {}).items():
        if opts_domain in written:
            continue
        opts_msg: dict[str, Any] = {
            "type": "config/entity_registry/update",
            "entity_id": entity_id,
            "options_domain": opts_domain,
            "options": save[opts_domain],
        }
        try:
            opts_result = await client.run_ws_command(opts_msg)
        except (HomeAssistantCommandError, *NO_ANSWER_ERRORS) as failure:
            partial = bool(options_succeeded) or has_registry_updates
            msg_prefix = (
                "Partially updated entity; failed updating options for"
                if partial
                else "Failed to update options for"
            )
            # `options_succeeded` is the form an agent can send again;
            # `updates_applied` the prose list, with the other updates.
            options_failure_context: dict[str, Any] = {
                "entity_id": entity_id,
                "options_domain": opts_domain,
                "partial": partial,
                "options_succeeded": options_succeeded,
                "updates_applied": list(updates_made),
            }
            # Only include entity_entry when something actually mutated
            # and the reply carries entries, as for an exposure failure.
            if partial and include_entity_entry:
                options_failure_context["entity_entry"] = entity_entry
            if isinstance(failure, HomeAssistantCommandError):
                raise_entity_refusal(
                    f"{msg_prefix} domain '{opts_domain}'",
                    failure,
                    entity_id,
                    context=options_failure_context,
                )
            if not isinstance(failure, HomeAssistantCommandNotSent):
                options_failure_context["write_outcome_unknown"] = True
            exception_to_structured_error(failure, options_failure_context)
        # HA returns the cumulative entity_entry on each per-domain
        # call, so last-call-wins reassignment leaves the final loop
        # iteration carrying the full state.
        entity_entry = opts_result.get("entity_entry", entity_entry)
        options_succeeded[opts_domain] = opts_sub
        updates_made.append(f"options[{opts_domain}]={default_code_redacted(opts_sub)}")

    return entity_entry, options_succeeded
