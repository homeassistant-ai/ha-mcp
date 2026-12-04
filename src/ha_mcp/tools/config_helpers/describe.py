"""Describe a helper's fields from Home Assistant itself (issue #2632).

Flow-based helpers are described from the live config flow (or the options
flow of an existing entry), which is what the HA UI renders. Storage helpers
are described from Core's own create schema, served by the ``ha_mcp_tools``
component (tools entry or embedded server entry). The few fields whose Core
validator does not serialize (an icon, schedule days) are named as untyped,
not typed by hand. Without the component Core offers no field list for a
storage helper, and the response says so: Core validates the write.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ...client.rest_client import HomeAssistantConnectionError
from ...errors import ErrorCode, create_error_response
from ...redaction import redact_flow_schema, redaction_enabled
from ..component_api import COMPONENT_INSTALL_HINT, component_serves
from ..component_flow import (
    core_field_text,
    core_flow_step,
    flow_outline,
    steps_after,
)
from ..component_helper_collections import fetch_helper_schemas, read_helper_item
from ..config_entry_flow import config_entry_of_domain
from ..config_entry_flow_errors import (
    FlowRef,
    abort_reason_text,
    progress_action_text,
)
from ..config_entry_flow_introspect import abort_probe_flow, menu_choices
from ..flow_translations import (
    field_help,
    strings_in_language,
    strings_unread_warning,
)
from ..helpers import exception_to_structured_error, raise_tool_error
from .listing import listed_items
from .schemas import SIMPLE_HELPER_TYPES

# A select that also takes a custom value (units, device classes) lists
# suggestions, so a long list is truncated: the first values show the format.
# A select whose answer must be one of its options is shown in full.
MAX_OPTIONS = 12

_Submit = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

# The keys compact_field handles or drops itself (``optional`` is implied by a
# missing ``required``); any other key Core sends with a field, such as a
# serialized validator's ``valueMin``, is passed on as sent. A selector's
# settings go through _compact_selector.
_FIELD_KEYS = frozenset(
    {"name", "required", "optional", "secret", "selector", "schema", "type"}
    | {"default", "description", "label", "suggested_value", "options"}
)


def _option_values(options: list[Any], *, suggestions: bool = False) -> list[Any]:
    """The values of a select's options (``[value, label]`` pairs, Core's
    ``{"value", "label"}`` rows or plain values), truncated like ``_options``."""
    values = [
        o[0]
        if isinstance(o, list | tuple)
        else o.get("value")
        if isinstance(o, dict)
        else o
        for o in options
    ]
    return _truncated(values) if suggestions else values


def _truncated(options: list[Any]) -> list[Any]:
    if len(options) <= MAX_OPTIONS:
        return options
    return [*options[:MAX_OPTIONS], f"...{len(options) - MAX_OPTIONS} more"]


def _options(options: Sequence[Any], *, suggestions: bool) -> list[Any]:
    """A select's options as Core sends them, labels included."""
    return _truncated(list(options)) if suggestions else list(options)


def _compact_selector(selector: dict[str, Any]) -> dict[str, Any]:
    kind, cfg = next(iter(selector.items()))
    cfg = cfg if isinstance(cfg, dict) else {}
    out: dict[str, Any] = {"type": kind}
    for key, value in cfg.items():
        if key == "type":
            # A text selector's own type (password, email, url) is kept: it is
            # how a secret field stays recognisable.
            if isinstance(value, str):
                out["input_type"] = value
        elif value is None or key in out:
            continue
        elif key == "options" and isinstance(value, list | tuple):
            out["options"] = _options(value, suggestions=bool(cfg.get("custom_value")))
        else:
            out[key] = value
    return out


def compact_field(field: dict[str, Any]) -> dict[str, Any]:
    """One HA schema field (flow selector or serialized voluptuous) in brief:
    its name, requiredness, current value, Core's label and help text, and
    the rest as Core sends it."""
    out: dict[str, Any] = {"name": field.get("name")}
    if field.get("required"):
        out["required"] = True
    if field.get("secret") is True:
        out["secret"] = True
    if isinstance(field.get("selector"), dict) and field["selector"]:
        out.update(_compact_selector(field["selector"]))
    elif field.get("type") in {"expandable", "grid"}:
        out["type"] = "section"
        out["fields"] = [compact_field(f) for f in field.get("schema", [])]
    else:
        if "type" in field:
            out["type"] = field["type"]
        if isinstance(field.get("options"), list | tuple):
            out["options"] = _options(field["options"], suggestions=False)
    out.update(
        {k: v for k, v in field.items() if k not in _FIELD_KEYS and k not in out}
    )
    if field.get("default") is not None:
        out["default"] = field["default"]
    out.update(_texts_and_current(field))
    return out


def _texts_and_current(field: dict[str, Any]) -> dict[str, Any]:
    """A field's ``label``, help ``description`` and ``current`` value."""
    out: dict[str, Any] = {}
    if isinstance(field.get("label"), str):
        out["label"] = field["label"]
    description = field.get("description")
    if isinstance(description, str):
        out["description"] = description
    elif isinstance(description, dict) and "suggested_value" in description:
        out["current"] = description["suggested_value"]
    if "suggested_value" in field:
        # Core's formatter lifts the current value out of ``description``.
        out["current"] = field["suggested_value"]
    return out


def compact_schema(schema: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if redaction_enabled():
        schema = redact_flow_schema(schema)
    return [compact_field(f) for f in schema if isinstance(f, dict)]


def _untyped(core_fields: list[dict[str, Any]]) -> list[str]:
    """The fields Core's serializer gave no type: their validator is a plain
    function (an icon, a duration, a list of time ranges), which a schema
    cannot describe. They are named as such, not typed by hand."""
    return [
        field["name"]
        for field in core_fields
        if "type" not in field and "selector" not in field and field.get("name")
    ]


_UNTYPED_NOTE = (
    "Home Assistant's schema gives no type for untyped_fields: their "
    "validator is a function, which cannot be described. Home Assistant "
    "validates the value on write and its error says what it expects."
)


def _section_fields(field: dict[str, Any]) -> list[dict[str, Any]]:
    """The fields of a section, as ``compact_field`` lists them. Any other
    field's ``fields`` is a selector's own setting, such as an object
    selector's mapping of its key/value sub-fields (#3304), and is no
    section."""
    return field["fields"] if field.get("type") == "section" else []


def _with_help(
    fields: list[dict[str, Any]],
    help_text: dict[str, dict[str, str]],
    prefix: str = "",
) -> None:
    """Put each field's ``label`` and help ``description`` on it."""
    for field in fields:
        key = f"{prefix}{field['name']}"
        for kind, text in help_text.get(key, {}).items():
            field.setdefault(kind, text)
        _with_help(_section_fields(field), help_text, f"{field['name']}.")


def _translated_selects(
    schema: Any, prefix: str = ""
) -> dict[str, tuple[str, list[Any]]]:
    """Each select whose options Core labels in its ``selector`` strings, by
    field name (``<section>.<field>`` in a section, as ``_with_help`` keys
    it): the translation key and the option values."""
    selects: dict[str, tuple[str, list[Any]]] = {}
    for field in schema if isinstance(schema, list) else []:
        if not isinstance(field, dict):
            continue
        if isinstance(field.get("schema"), list):
            selects.update(
                _translated_selects(field["schema"], f"{field.get('name')}.")
            )
            continue
        selector = field.get("selector")
        cfg = selector.get("select") if isinstance(selector, dict) else None
        if isinstance(cfg, dict) and isinstance(cfg.get("translation_key"), str):
            # The options compact_field keeps; its remainder marker has no label.
            options = _option_values(
                cfg.get("options") or [], suggestions=bool(cfg.get("custom_value"))
            )
            selects[f"{prefix}{field.get('name')}"] = (cfg["translation_key"], options)
    return selects


def _put_labels(
    fields: list[dict[str, Any]], labels: dict[str, dict[str, str]], prefix: str = ""
) -> None:
    for field in fields:
        key = f"{prefix}{field['name']}"
        if key in labels:
            field["option_labels"] = labels[key]
        _put_labels(_section_fields(field), labels, f"{field['name']}.")


async def _with_option_labels(
    client: Any, domain: str, fields: list[dict[str, Any]], schema: Any
) -> str | None:
    """The label the HA UI shows for each option of a translated select; a
    warning when Core's strings could not be read."""
    selects = _translated_selects(schema)
    if not selects:
        return None
    strings, unread = await strings_in_language(client, domain, "selector")
    if strings is None:
        return strings_unread_warning(domain)
    labels: dict[str, dict[str, str]] = {}
    for name, (key, options) in selects.items():
        prefix = f"component.{domain}.selector.{key}.options."
        found = {
            o: strings[f"{prefix}{o}"] for o in options if f"{prefix}{o}" in strings
        }
        if found:
            labels[name] = found
    _put_labels(fields, labels)
    return unread


async def _with_field_texts(
    client: Any,
    described: dict[str, Any],
    domain: str | None,
    path: str,
    step: dict[str, Any],
    placeholders: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Put Core's label and help text on ``described["fields"]``, from Home
    Assistant's flow formatter where it runs, else from Core's strings.
    Returns the strings it read, for ``_later_form``; ``None`` on the formatter
    path, where the outline already carries the later forms' texts."""
    step_id = step.get("step_id")
    if not step_id:
        return None
    core = await core_flow_step(client, path, step, placeholders)
    if core is not None:
        _with_help(described["fields"], core_field_text(core.get("fields") or []))
        return None
    if not domain:
        return None
    strings, unread = await strings_in_language(client, domain, path.partition(".")[0])
    if strings is None:
        described["warnings"] = [strings_unread_warning(domain)]
        return None
    if unread:
        described["warnings"] = [unread]
    filled = {**(placeholders or {}), **(step.get("description_placeholders") or {})}
    help_text = field_help(strings, domain, path, step_id, filled)
    _with_help(described["fields"], help_text)
    return strings


async def describe_form(
    client: Any,
    domain: str | None,
    path: str,
    step: dict[str, Any],
    placeholders: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A flow form in brief: ``fields`` with Core's label and help text for
    each (and a select's ``option_labels``), ``more_forms``/``note`` unless
    the form is the flow's last, and ``warnings`` when Core's strings could
    not be read.

    ``path`` is the flow's place in ``strings.json``: ``config``, ``options``,
    ``config_subentries.<type>`` or ``issues.<key>.fix_flow``. The texts come
    from Home Assistant's flow formatter where it runs, otherwise from Core's
    strings, which need a ``domain``; either way they are filled with the
    step's ``description_placeholders`` over ``placeholders`` (a fix flow's
    issue placeholders).
    """
    fields = compact_schema(step.get("data_schema") or [])
    described: dict[str, Any] = {"fields": fields}
    step_id = step.get("step_id")
    strings = await _with_field_texts(
        client, described, domain, path, step, placeholders
    )
    if step_id and domain:
        unread = await _with_option_labels(
            client, domain, fields, step.get("data_schema")
        )
        if unread and unread not in described.get("warnings", []):
            described.setdefault("warnings", []).append(unread)
    declared = None
    outline_lost = False
    if step_id and domain and path in ("config", "options"):
        try:
            outline = await flow_outline(client, domain, path)
        except HomeAssistantConnectionError:
            # The flow is already at this step: the form goes back without
            # its later forms rather than not at all.
            outline, outline_lost = None, True
            described.setdefault("warnings", []).append(_OUTLINE_LOST_WARNING)
        declared = steps_after(outline, step_id) if outline is not None else None
    if declared is None:
        # Core's flow is not declared as steps, or no component reads the
        # declaration: only the step itself says.
        described.update(_later_forms(step))
        if (
            "note" in described
            # The component outlines no fix flow.
            and not path.startswith("issues.")
            and not outline_lost
            and not await component_serves(client, "flow_outline")
        ):
            described["note"] += (
                " The ha_mcp_tools component lists a flow's later forms up "
                f"front. {COMPONENT_INSTALL_HINT}"
            )
    elif declared:
        described["later_forms"] = [
            _later_form(later, always, strings, domain, path)
            for later, always in declared
        ]
        described["note"] = _LATER_FORMS_NOTE + (
            _LATER_FORMS_EDIT_NOTE if path == "options" else ""
        )
    return described


_OUTLINE_LOST_WARNING = (
    "The flow's later forms could not be read: the connection to Home "
    "Assistant was lost while reading them. This form is complete; each "
    "later form is returned by the call that answers the one before it."
)
_LATER_FORMS_NOTE = (
    "later_forms are the steps Home Assistant's flow declares after this one. "
    "A config list answers this form and later ones in one call, one object "
    "per form. A form marked fields_depend_on_answers is built from the "
    "earlier answers and is returned by the call that answers the form "
    "before it; one marked may_follow is an unverified candidate: Home "
    "Assistant picks the next step from the answers, and the declaration does "
    "not say which of these it can pick."
)
_LATER_FORMS_EDIT_NOTE = (
    " A later form's current values are shown when the flow reaches it."
)


def _later_form(
    step: dict[str, Any],
    always: bool,
    strings: dict[str, Any] | None,
    domain: str | None,
    path: str,
) -> dict[str, Any]:
    """One declared later step, in brief."""
    step_id = step["step_id"]
    form: dict[str, Any] = {"step_id": step_id}
    if step.get("type") == "menu":
        form["menu_options"] = step.get("menu_options") or "depends_on_answers"
    elif step.get("schema_from_answers"):
        form["fields_depend_on_answers"] = True
    else:
        # No schema: Core shows no form at this step.
        form["fields"] = compact_schema(step.get("data_schema") or [])
        if strings is not None and domain:
            _with_help(form["fields"], field_help(strings, domain, path, step_id))
    if not always:
        form["may_follow"] = True
    return form


_LATER_FORM_TAIL = (
    "A later form is returned, with a flow_id, by the call that answers this one."
)
# ``last_step`` is False when a later form follows and None when the flow does
# not say, which many flows do, single-form ones included.
_MORE_FORMS = {
    False: (
        "yes",
        "Home Assistant asks for more fields on a later form, whose fields can "
        "depend on these answers. ",
    ),
    None: (
        "depends_on_answers",
        "Home Assistant did not say whether more forms follow. If one does, its "
        "fields can depend on these answers. ",
    ),
}


def _later_forms(step: dict[str, Any]) -> dict[str, Any]:
    """Say whether HA asks for more fields on a later form, or leaves it open."""
    more = _MORE_FORMS.get(step.get("last_step"))
    if more is None:
        return {}
    answer, lead = more
    return {"more_forms": answer, "note": lead + _LATER_FORM_TAIL}


def refuse_menu_choice(menu_choice: str, why: str, **context: Any) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"menu_choice {menu_choice!r} does not apply: {why}.",
            context={"menu_choice": menu_choice, **context},
            suggestions=[
                "Drop menu_choice"
                + (", or pass one of menu_options" if "menu_options" in context else "")
            ],
        )
    )


async def _progress_context(
    client: Any, flow: FlowRef, step: dict[str, Any]
) -> dict[str, Any]:
    """A progress step's ``progress_action`` and its text; else nothing."""
    if step.get("type") != "progress":
        return {}
    return {
        "progress_action": step.get("progress_action"),
        **await progress_action_text(client, flow, step),
    }


async def describe_step(
    client: Any,
    step: dict[str, Any],
    *,
    flow: FlowRef,
    menu_choice: str | None,
    submit: _Submit,
    abort: Callable[[str], Awaitable[Any]],
    menu_note: str,
) -> dict[str, Any]:
    """Describe a flow's first step, or the form behind ``menu_choice``, then
    abort the flow, also when describing it fails.

    A step that is not a form, menu or abort raises, except a
    ``create_entry`` reached through ``menu_choice``, which is reported.
    """
    flow_id = step.get("flow_id")
    try:
        chosen: dict[str, Any] = {}
        if step.get("type") == "menu":
            choices = menu_choices(step)
            if menu_choice is None:
                return {
                    "flow_type": "menu",
                    "step_id": step.get("step_id"),
                    "menu_options": choices,
                    "note": menu_note,
                }
            if menu_choice not in choices:
                refuse_menu_choice(
                    menu_choice,
                    "the flow's menu does not offer it",
                    menu_options=choices,
                )
            step = await submit(step["flow_id"], {"next_step_id": menu_choice})
            chosen = {"menu_choice": menu_choice}
        elif menu_choice is not None and step.get("type") not in (
            "abort",
            "create_entry",
        ):
            # Not refused: an abort is reported below, and a finished flow
            # gets the no-form error.
            refuse_menu_choice(
                menu_choice, f"the flow opens with a {step.get('type')}, not a menu"
            )
        step_type = step.get("type")
        if step_type == "abort":
            return {
                "flow_type": "abort",
                **chosen,
                "aborted": step.get("reason"),
                **await abort_reason_text(client, flow, step),
            }
        if step_type == "menu":
            return {
                "flow_type": "menu",
                "step_id": step.get("step_id"),
                **chosen,
                "menu_options": menu_choices(step),
            }
        if step_type == "create_entry" and chosen:
            # Core saved what the menu choice selected.
            return {"flow_type": "create_entry", **chosen, "title": step.get("title")}
        if step_type != "form":
            progress = await _progress_context(client, flow, step)
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    f"The flow reached a {step_type!r} step, which has no form to "
                    "describe; the flow is being aborted",
                    suggestions=[
                        "Run this flow in the Home Assistant UI "
                        "(Settings > Devices & Services)."
                    ],
                    context={"step_id": step.get("step_id"), **chosen, **progress},
                )
            )
        return {
            "flow_type": "form",
            "step_id": step.get("step_id"),
            **chosen,
            **await describe_form(client, flow.domain, flow.path, step),
        }
    finally:
        if flow_id:
            await abort_probe_flow(abort, flow_id)


async def _describe_flow(
    client: Any, helper_type: str, menu_choice: str | None, entry_id: str | None
) -> dict[str, Any]:
    if entry_id is not None:
        if menu_choice:
            refuse_menu_choice(
                menu_choice,
                "an existing helper is described by its options",
                helper_type=helper_type,
            )
        await config_entry_of_domain(client, entry_id, helper_type)
        return {
            "source": "options_flow",
            **await describe_step(
                client,
                await client.start_options_flow(entry_id),
                flow=FlowRef(helper_type, "options", entry_id),
                menu_choice=None,
                submit=client.submit_options_flow_step,
                abort=client.abort_options_flow,
                menu_note="This helper's options flow opens with a menu; its "
                "forms are not described.",
            ),
        }

    try:
        return {
            "source": "config_flow",
            **await describe_step(
                client,
                await client.start_config_flow(helper_type),
                flow=FlowRef(helper_type, "config"),
                menu_choice=menu_choice,
                submit=client.submit_config_flow_step,
                abort=client.abort_config_flow,
                menu_note="Pass menu_choice to describe one of these sub-types.",
            ),
        }
    except ToolError:
        raise
    except Exception:  # noqa: BLE001
        # The flow could not be started or read: a menu_choice HA rejects, an
        # integration that fails to load, a timeout. Never "no fields".
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER
                if menu_choice
                else ErrorCode.SERVICE_CALL_FAILED,
                f"Home Assistant returned no setup form for {helper_type}"
                + (f" with menu_choice {menu_choice!r}" if menu_choice else "")
                + ".",
                context={"helper_type": helper_type, "menu_choice": menu_choice},
                suggestions=[
                    f"ha_config_list_helpers({helper_type!r}, describe=True) "
                    "without menu_choice lists the sub-types"
                ]
                if menu_choice
                else ["Check the Home Assistant log for the integration's setup"],
            )
        )


async def _stored_item(
    client: Any, helper_type: str, helper_id: str
) -> dict[str, Any] | None:
    by_entity = "." in helper_id
    read = await read_helper_item(
        client,
        helper_type,
        entity_id=helper_id if by_entity else None,
        item_id=None if by_entity else helper_id,
    )
    if read is not None:
        item = read.get("item", read)
        return item if isinstance(item, dict) else None
    item_id: Any = helper_id
    if by_entity:  # the legacy list is keyed by the entity's unique_id
        entry = await client.send_websocket_message(
            {"type": "config/entity_registry/get", "entity_id": helper_id}
        )
        registered = entry.get("result") if isinstance(entry, dict) else None
        item_id = registered.get("unique_id") if isinstance(registered, dict) else None
        if not item_id:
            return None
    result = await client.send_websocket_message({"type": f"{helper_type}/list"})
    items = listed_items(result.get("result") if isinstance(result, dict) else result)
    return next(
        (i for i in items if isinstance(i, dict) and i.get("id") == item_id), None
    )


async def _describe_simple(
    client: Any, helper_type: str, helper_id: str | None
) -> dict[str, Any]:
    core = await fetch_helper_schemas(client)
    core_fields = (core or {}).get(helper_type, {}).get("create")
    item = None
    if helper_id:
        item = await _stored_item(client, helper_type, helper_id)
        if item is None:
            raise_tool_error(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    f"No {helper_type} with id or entity_id {helper_id!r} was found.",
                    context={"helper_type": helper_type, "helper_id": helper_id},
                    suggestions=[f"ha_config_list_helpers({helper_type!r}) lists them"],
                )
            )
    if not core_fields:
        # Core has no command that lists a storage helper's fields.
        out: dict[str, Any] = {
            "source": "unavailable",
            "note": (
                f"Home Assistant's field list for {helper_type} is read "
                "through the ha_mcp_tools component, which is not installed "
                "or does not serve it. Send the fields under Home "
                "Assistant's own names: it validates the write, and its "
                f"error names a wrong or missing field. {COMPONENT_INSTALL_HINT}"
            ),
        }
        if item is not None:
            out["stored"] = item
        return out
    out = {"source": "core_schema", "fields": compact_schema(core_fields)}
    if untyped := _untyped(core_fields):
        out.update(untyped_fields=untyped, note=_UNTYPED_NOTE)
    if item is not None:
        for field in out["fields"]:
            if field["name"] in item:
                field["current"] = item[field["name"]]
    return out


async def _describe_helper(
    client: Any,
    helper_type: str,
    *,
    menu_choice: str | None = None,
    helper_id: str | None = None,
) -> dict[str, Any]:
    """The fields ha_config_set_helper takes in ``config`` for ``helper_type``.

    ``helper_id`` adds each field's current value: the config entry id for a
    flow helper (read via its options flow), or the storage id / entity_id
    for a storage helper.
    """
    # ha_config_list_helpers checked the type: not storage means a helper flow.
    if helper_type not in SIMPLE_HELPER_TYPES:
        described = await _describe_flow(client, helper_type, menu_choice, helper_id)
    else:
        if menu_choice:
            refuse_menu_choice(
                menu_choice,
                f"{helper_type} is a storage helper",
                helper_type=helper_type,
            )
        described = await _describe_simple(client, helper_type, helper_id)
    return {"helper_type": helper_type, **described}


async def describe_helper_response(
    client: Any,
    helper_type: str,
    menu_choice: str | None,
    helper_id: str | None,
    *,
    describe: bool = True,
) -> dict[str, Any]:
    """``ha_config_list_helpers(describe=True)``: the tool response.

    Also reached when a describe-only parameter is passed without describe,
    which is refused rather than silently listing.
    """
    if not describe:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "menu_choice and helper_id apply only with describe=True.",
                context={"helper_type": helper_type},
                suggestions=["Pass describe=True, or drop these parameters"],
            )
        )
    if helper_type == "all":
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "describe needs a single helper_type, not 'all'.",
            )
        )
    try:
        described = await _describe_helper(
            client, helper_type, menu_choice=menu_choice, helper_id=helper_id
        )
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        exception_to_structured_error(
            e, context={"helper_type": helper_type, "helper_id": helper_id}
        )
    return {"success": True, **described}
