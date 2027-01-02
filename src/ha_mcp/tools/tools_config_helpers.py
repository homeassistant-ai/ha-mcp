"""List, describe, create and update storage and flow helpers."""

import logging
from typing import Annotated, Any, Literal

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..errors import ErrorCode, create_error_response
from ..strict_bps import BestPracticeKeyParam
from .auto_backup import with_auto_backup
from .coercion import JSON_STRING_COERCION, parse_string_list_param
from .component_helper_collections import storage_helper_types
from .config_entry_backup import flow_helper_entry_target, helper_backup_id
from .config_helpers.core_payload import storage_fields
from .config_helpers.create import _execute_create_simple_helper
from .config_helpers.describe import describe_helper_response
from .config_helpers.flow import _handle_flow_helper, _handle_set_config_subentry
from .config_helpers.listing import helper_records, helpers_response
from .config_helpers.registry import (
    _check_name_collision,
    validate_registry_ids,
)
from .config_helpers.schemas import SIMPLE_CONFIG_KEYS_DESCRIPTION
from .config_helpers.typed_config import _core_schema_context
from .config_helpers.update import _execute_update_simple_helper
from .config_helpers.validation import (
    _reject_inapplicable_params,
    _validate_set_helper_action,
)
from .config_write_helpers import (
    augment_error_dict_with_skill_content,
    augment_tool_error_with_skill_content,
)
from .flow_catalog import helper_catalog, refuse_without_catalog
from .helper_flows import require_helper_type
from .helpers import (
    clear_or_keep,
    exception_to_structured_error,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
)
from .response_helpers import warn_ignored
from .tool_hints import read_only_hints, write_hints

logger = logging.getLogger(__name__)


def _paging(limit: int | None, offset: int) -> dict[str, int | None]:
    """The paging parameters a call set."""
    return {"limit": limit, "offset": offset or None}


class HelperConfigTools:
    """Encapsulates helper configuration tools for ha_config_list_helpers and ha_config_set_helper."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @tool(
        name="ha_config_list_helpers",
        tags={"Helper Entities"},
        annotations=read_only_hints("List Helpers", open_world=False),
    )
    @log_tool_usage
    async def ha_config_list_helpers(
        self,
        helper_type: Annotated[
            str,
            Field(
                description="A helper type, or 'all' for every helper. ha_config_list_helpers('all', catalog=True) lists the types."
            ),
        ],
        limit: Annotated[
            int | None,
            Field(
                default=None,
                ge=1,
                le=500,
                description="Max helpers to return per page (default 100)",
            ),
        ] = None,
        offset: Annotated[
            int,
            Field(
                default=0,
                ge=0,
                description="Number of helpers to skip for pagination",
            ),
        ] = 0,
        describe: Annotated[
            bool,
            Field(
                description=(
                    "Instead of listing, return what ha_config_set_helper "
                    "takes in config for helper_type, from Home Assistant: a "
                    "flow helper's first step under `step` (the form the HA "
                    "UI shows; the flow is closed again), a storage helper's "
                    "schema fields under `fields`."
                )
            ),
        ] = False,
        menu_choice: Annotated[
            str | None,
            Field(
                description=(
                    "describe only: the menu option to pick when the flow "
                    "opens with a menu (template, group), e.g. 'sensor'; the "
                    "step behind it is returned. A choice that finishes the "
                    "flow saves the helper (step type create_entry)."
                )
            ),
        ] = None,
        helper_id: Annotated[
            str | None,
            Field(
                description=(
                    "describe only: an existing helper, by its storage id, its "
                    "config entry id or the entity_id of one of its entities. A flow helper "
                    "returns its options flow's step, whose fields carry the "
                    "current values as `suggested_value`; a storage helper "
                    "adds its stored item under `stored`."
                )
            ),
        ] = None,
        catalog: Annotated[
            bool,
            Field(
                description=(
                    "Instead of listing helpers, list the helper types that "
                    "can be created (Home Assistant's Create helper dialog), "
                    "each with its name, categories and whether it is set up "
                    "by a config flow; helper_type 'all' or one type. A "
                    "storage type outside that dialog returns storage_helper: true."
                )
            ),
        ] = False,
        category: Annotated[
            str | None,
            Field(
                description="catalog only: keep the entries in this Home Assistant category or its subcategories, e.g. 'helpers', 'helpers.calculate_value', 'local_services', 'energy'."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """List Home Assistant helpers of a specific type with their configurations.

        Returns one page of helpers; `total_count` and `has_more` report the full
        set. A storage helper is the item Home Assistant's ``{type}/list`` sends
        (its stored `id`, `name` and settings), with its entity-registry row
        beside as `entity`, Home Assistant's own registry row (`entity_id`,
        `name`, `area_id`, `labels`, ...; null when the registry holds none). A
        rename through the entity registry (ha_set_entity) shows in `entity`, not
        in the stored item. ha_config_set_helper takes `id` or
        `entity.entity_id`. `person` adds its YAML persons, each record marked by
        `source` ("storage" or "config").

        A helper configured in YAML is listed as Home Assistant's Helpers page
        lists it, by its `entity_id` and `name` with `editable: false`: change it
        in YAML, not with ha_config_set_helper.

        A flow helper is the config entry Home Assistant sends (`entry_id`,
        `title`, `state`, `disabled_by`, ...), with its `options` and the
        registry rows of its entities as `entities`; a custom helper
        integration's options are withheld, marked `options_withheld`.

        Without the ha_mcp_tools component, a storage type lists Home
        Assistant's items without `entity` or YAML helpers, with a warning, and flow types and
        "all" return COMPONENT_NOT_INSTALLED. With helper_type="all", each
        record carries its own `helper_type`.

        Call describe=True before ha_config_set_helper; for a flow helper it
        adds the later_forms Home Assistant declares.

        WHEN NOT TO USE:
        - A helper's current state: ha_get_state.
        - Zones: ha_get_zone and ha_set_zone.
        - Finding entities by name, area or label: ha_search.

        EXAMPLES:
        - List all counters: ha_config_list_helpers("counter")
        - List every helper type at once: ha_config_list_helpers("all")
        - Next page: ha_config_list_helpers("input_boolean", offset=100)
        - Fields for a template sensor:
          ha_config_list_helpers("template", describe=True, menu_choice="sensor")
        - Helper types that calculate a value:
          ha_config_list_helpers("all", catalog=True, category="helpers.calculate_value")

        For detailed helper documentation, use ha_get_skill_guide.
        """
        await require_helper_type(self._client, helper_type, "all")
        if catalog or category is not None:
            found = await _catalog_response(
                self._client, helper_type, category, catalog=catalog
            )
            given = {
                "describe": describe,
                "menu_choice": menu_choice,
                "helper_id": helper_id,
                **_paging(limit, offset),
            }
            warn_ignored(
                found,
                [name for name, value in given.items() if value],
                "catalog=True lists what can be set up, not what is configured",
            )
            return found
        if describe or menu_choice is not None or helper_id is not None:
            described = await describe_helper_response(
                self._client, helper_type, menu_choice, helper_id, describe=describe
            )
            warn_ignored(
                described,
                [name for name, value in _paging(limit, offset).items() if value],
                "describe returns one form, not a list",
            )
            return described
        try:
            helpers, warnings = await helper_records(self._client, helper_type)
            return helpers_response(
                helper_type, helpers, warnings, offset=offset, limit=limit or 100
            )
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error listing helpers: {e}")
            exception_to_structured_error(
                e,
                context={"helper_type": helper_type},
                suggestions=[
                    "Check Home Assistant connection",
                ],
            )
            return (
                None  # exception_to_structured_error always raises; explicit for CodeQL
            )

    @tool(
        name="ha_config_set_helper",
        tags={"Helper Entities"},
        annotations=write_hints(
            "Create or Update Helper",
            destructive=True,
            idempotent=False,
            open_world=False,
        ),
    )
    @with_auto_backup(
        domain_fn=lambda kw: f"helper_{kw.get('helper_type', 'unknown')}",
        id_fn=helper_backup_id,
        # Any other flow call can save, since Core runs the step when a flow
        # opens and on a re-read; an abort cannot.
        skip_fn=lambda kw: bool(kw.get("abort")),
        id_resolver=flow_helper_entry_target,
    )
    @log_tool_usage
    async def ha_config_set_helper(
        self,
        helper_type: Annotated[
            str,
            Field(
                description="A type from ha_config_list_helpers('all', catalog=True), or 'config_subentry'."
            ),
        ],
        name: Annotated[
            str | None,
            Field(
                description=(
                    "Display name. Home Assistant decides which SIMPLE helper "
                    "types need one to be created; optional on an update. "
                    "Creating a FLOW helper, it answers the "
                    "form's `name` field when the form has one and config "
                    "sets none; a FLOW update does not use it (rename the "
                    "entity with ha_set_entity). config_subentry: only with "
                    "subentry_id, renaming that subentry without a flow; "
                    "refused with subentry_type, config or the flow arguments."
                ),
                default=None,
            ),
        ] = None,
        helper_id: Annotated[
            str | None,
            Field(
                description=(
                    "The helper's storage id ('my_button'), not the name of its "
                    "entity, or its full entity_id ('input_button.my_button'); "
                    "for a FLOW helper its config entry id or the entity_id of "
                    "one of its entities. Omit to create a new helper."
                ),
                default=None,
            ),
        ] = None,
        entry_id: Annotated[
            str | None,
            Field(
                description=(
                    "Parent config entry ID when helper_type='config_subentry'. "
                    "Use ha_get_integration() to find entry IDs. Refused for a "
                    "helper: its own config entry ID goes in helper_id."
                ),
                default=None,
            ),
        ] = None,
        subentry_type: Annotated[
            str | None,
            Field(
                description=(
                    "Integration-defined subentry type when "
                    "helper_type='config_subentry'."
                ),
                default=None,
            ),
        ] = None,
        subentry_id: Annotated[
            str | None,
            Field(
                description=(
                    "Existing config subentry ID to reconfigure (or, with "
                    "name, rename) when helper_type='config_subentry'."
                ),
                default=None,
            ),
        ] = None,
        icon: Annotated[
            str | None,
            Field(
                description="Material Design Icon (e.g., 'mdi:bell'); '' or ' ' clears it. A storage helper's icon goes into its stored config when Home Assistant's schema for the type has an icon field, as the helper's own dialog stores it, and the entity registry is left alone; otherwise (person, tag, or another type without the ha_mcp_tools component) it goes into the entity registry. An icon override in the entity registry is set or cleared with ha_set_entity. Restoring a storage helper's automatic backup also puts back its registry icon, unless the backup predates registry icons being recorded; a flow helper's backup holds no icon, so its restore does not set one",
                default=None,
            ),
        ] = None,
        area_id: Annotated[
            str | None,
            Field(
                description="Area ID for the helper; '' or ' ' clears it", default=None
            ),
        ] = None,
        labels: Annotated[
            str | list[str] | None,
            JSON_STRING_COERCION,
            Field(description="Labels to categorize the helper", default=None),
        ] = None,
        category: Annotated[
            str | None,
            Field(
                description="Category ID for this helper (ha_config_get_category(scope='helpers') lists them, ha_config_set_category() creates one); '' or ' ' clears it.",
                default=None,
            ),
        ] = None,
        config: Annotated[
            dict[str, Any] | list[dict[str, Any]] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Type-specific fields. On update it is a patch: a field "
                    "you omit keeps its current value, and a SIMPLE type's "
                    "field set to null is removed. SIMPLE types take "
                    f"these keys: {SIMPLE_CONFIG_KEYS_DESCRIPTION} "
                    "FLOW types and config_subentry: the answers to the form "
                    "the flow is at, under the names of the step's fields (a "
                    "section, a field with its own `schema`, is answered as "
                    "an object under the section's name). On an update a "
                    "field you omit is sent as the form shows it (its "
                    "`suggested_value`); a field set to null is left empty. "
                    "Home Assistant validates the answer. A list answers "
                    "several forms: one object per form, in the order Home "
                    "Assistant asks for them."
                ),
                default=None,
            ),
        ] = None,
        menu_choice: Annotated[
            str | None,
            Field(
                description=(
                    "FLOW types and config_subentry: the option to pick at a "
                    "menu step (template and group open with one)."
                ),
                default=None,
            ),
        ] = None,
        flow_id: Annotated[
            str | None,
            Field(
                description=(
                    "Continue an open flow: the flow_id a previous call "
                    "returned, with the same helper_type and helper_id (or "
                    "entry_id, subentry_type and subentry_id)."
                ),
                default=None,
            ),
        ] = None,
        abort: Annotated[
            bool,
            Field(
                description="With flow_id: end the open flow without saving.",
                default=False,
            ),
        ] = False,
        wait: Annotated[
            bool,
            Field(
                description="Wait for helper entity to be queryable before returning. Set to False "
                "for bulk operations.",
                default=True,
            ),
        ] = True,
        action: Annotated[
            Literal["create", "update"] | None,
            Field(
                description=(
                    "Explicit intent: 'create' a new helper or 'update' an existing one. "
                    "Pass it so a helper_id typo fails as 'helper not found' instead of "
                    "creating a helper."
                ),
                default=None,
            ),
        ] = None,
        MandatoryBPS: Annotated[
            bool,
            Field(default=True),
        ] = True,
        # BestPracticeKey (#1779): consumed by StrictBpsMiddleware, never read
        # here — see strict_bps.py for the declaration contract.
        BestPracticeKey: BestPracticeKeyParam = None,
    ) -> dict[str, Any]:
        """Create or update Home Assistant helpers: storage types, every helper
        flow HA lists, and config subentries.

        MUST call ha_get_skill_guide OR refer to your locally installed skills first.
        ``helper-selection.md`` ships under ``skill_content`` by default.

        SIMPLE types use a storage collection and are written in one call.

        FLOW types: every helper flow Home Assistant lists, read from it at
        call time — template, group, utility_meter, derivative, min_max,
        threshold, integration, statistics, trend, ... and custom helper
        integrations. Creating one runs its config flow; `helper_id` (the
        config entry id, or an entity_id of the helper) runs its options flow instead.
        Do not create `otp` here although Home Assistant lists it: the user sets
        it up in the HA UI, since its secret is a credential they enroll in an
        authenticator app.

        CONFIG_SUBENTRY type: pass `entry_id` and `subentry_type`; with
        `subentry_id` the subentry's reconfigure flow runs, without it its
        create flow. `entry_id` + `subentry_id` + `name` renames it instead.

        Flows, one step per call, as the HA UI runs them: a call answers the
        step the flow is at and returns Home Assistant's next step unchanged
        under `step`, with the flow_id. A form's fields each carry Home
        Assistant's selector, label and help text (`suggested_value` on an
        edit; `option_labels` / `field_labels` on a translated select or
        object selector); a menu lists menu_options. Answer with flow_id and
        config (a form) or menu_choice (a menu); without either it returns the step
        again, and flow_id with abort=True ends the flow.
        Without flow_id a new flow starts: menu_choice answers its opening
        menu and config the form after it, so a one-form helper is created or
        updated in one call; without config the call returns the form, and
        its later_forms when the helper has more than one (statistics,
        history_stats, generic_thermostat, ...). With a config list the call
        answers form after form and returns at the first one Home Assistant
        rejects, or once the answers run out. A rejected form is an error
        with Core's text, and the flow stays open to correct it. Nothing is
        saved until the flow finishes. A call whose answer from Home Assistant
        is lost raises with status applied_but_unverified: check before
        retrying.

        WHEN NOT TO USE:
        - A zone: ha_set_zone.
        - An integration that is not a helper: ha_set_integration.
        - Removing a helper: ha_remove_helpers_integrations.
        - Renaming a flow helper's entity, or its registry settings alone:
          ha_set_entity.

        Behavior:
        - A SIMPLE update preserves type-specific fields not re-passed (a rename
          never wipes initial/icon/etc.).
        - Omitted `action`: update when `helper_id` (for a config subentry,
          `subentry_id`) is given, else create.
        - area_id, labels, category and icon are applied to a flow helper's
          entities by the call that finishes the flow.
        - A create whose name an existing helper of the type already has goes
          through: Home Assistant creates a second helper, and a warning gives
          the existing one's id.

        EXAMPLES:
        - input_number: ha_config_set_helper(helper_type="input_number", name="Target", config={"min": 0, "max": 100, "step": 5})
        - template sensor: ha_config_set_helper(helper_type="template", menu_choice="sensor", config={"name": "Room Temp", "state": "{{ states('sensor.x')|float }}", "unit_of_measurement": "°C"})
        - group: ha_config_set_helper(helper_type="group", menu_choice="light", config={"name": "Kitchen Lights", "entities": ["light.a", "light.b"]})
        - see a form first: ha_config_set_helper(helper_type="statistics"), then answer it: ha_config_set_helper(helper_type="statistics", flow_id="...", config={...})
        - several forms in one call: ha_config_set_helper(helper_type="statistics", config=[{"name": "Temp Mean", "entity_id": "sensor.temp"}, {"state_characteristic": "mean"}, {"sampling_size": 20}])
        - update one option: ha_config_set_helper(helper_type="group", helper_id="01HXYZ...", config={"hide_members": true})
        - config subentry: ha_config_set_helper(helper_type="config_subentry", entry_id="01HXYZ...", subentry_type="conversation", config={"name": "Local agent", "model": "gemma3:27b"})
        """
        try:
            area_id = clear_or_keep(area_id, "area_id")
            icon = clear_or_keep(icon, "icon")
            category = clear_or_keep(category, "category")
            menu_choice, flow_id = menu_choice or None, flow_id or None
            if helper_type == "config_subentry":
                _reject_inapplicable_params(
                    helper_type,
                    (
                        {
                            "helper_id": helper_id,
                            "icon": icon,
                            "area_id": area_id,
                            "labels": labels,
                            "category": category,
                        },
                        "helpers, not to config subentries.",
                        "Name an existing subentry with subentry_id",
                    ),
                )
                return await _handle_set_config_subentry(
                    self._client,
                    action,
                    entry_id,
                    subentry_type,
                    subentry_id,
                    config,
                    MandatoryBPS,
                    flow_id=flow_id,
                    menu_choice=menu_choice,
                    abort=abort,
                    name=name,
                )

            await require_helper_type(self._client, helper_type)
            has_flow = helper_type not in await storage_helper_types(self._client)
            flow_args = {"flow_id": flow_id, "menu_choice": menu_choice, "abort": abort}
            _reject_inapplicable_params(
                helper_type,
                (
                    {
                        "entry_id": entry_id,
                        "subentry_type": subentry_type,
                        "subentry_id": subentry_id,
                    },
                    "helper_type='config_subentry'.",
                    (
                        "Name an existing helper with helper_id; a flow helper's "
                        "config entry id goes there too"
                    ),
                ),
                (
                    {} if has_flow else flow_args,
                    (
                        "flow helpers and config subentries; "
                        f"helper_type='{helper_type}' is written in one call."
                    ),
                    None,
                ),
            )
            action = _validate_set_helper_action(action, helper_id, helper_type)  # type: ignore[assignment]
            async with _core_schema_context(self._client, helper_type, action):
                if has_flow:
                    return await _handle_flow_helper(
                        self._client,
                        helper_type,
                        name,
                        helper_id,
                        config,
                        area_id,
                        labels,
                        category,
                        wait,
                        icon=icon,
                        action=action,  # type: ignore[arg-type]
                        MandatoryBPS=MandatoryBPS,
                        flow_id=flow_id,
                        menu_choice=menu_choice,
                        abort=abort,
                    )

                # Home Assistant validates the fields itself (#2632).
                name, icon, fields = storage_fields(helper_type, config, name, icon)
                # Looked up before the create, which would match itself.
                name_check = None
                if action == "create":
                    name_check = await _check_name_collision(
                        self._client, helper_type, name
                    )

                try:
                    labels = parse_string_list_param(labels, "labels")
                except ValueError as e:
                    raise_tool_error(
                        create_error_response(
                            ErrorCode.VALIDATION_INVALID_PARAMETER,
                            f"Invalid list parameter: {e}",
                        )
                    )

                # Bug 16 (issue #1150): validate area_id / labels / category exist.
                await validate_registry_ids(
                    self._client,
                    area_id,
                    labels,
                    {"helpers": category},
                    fail_closed=True,
                )

                if action == "create":
                    created = await _execute_create_simple_helper(
                        self._client,
                        helper_type,
                        name,
                        icon,
                        area_id,
                        labels,
                        category,
                        wait,
                        MandatoryBPS,
                        fields,
                    )
                    if name_check is not None and (found := name_check.warnings()):
                        created.setdefault("warnings", []).extend(found)
                    return created

                if action != "update":
                    raise_tool_error(
                        create_error_response(
                            ErrorCode.INTERNAL_ERROR,
                            f"Unexpected action: {action}",
                        )
                    )

                # helper_id is guaranteed non-None by _validate_set_helper_action for update
                hid: str = helper_id  # type: ignore[assignment]
                # A bare id is a storage id, never turned into an entity_id.
                return await _execute_update_simple_helper(
                    self._client,
                    helper_type,
                    hid,
                    hid,
                    name,
                    icon,
                    area_id,
                    labels,
                    category,
                    wait,
                    MandatoryBPS,
                    fields,
                )

        except ToolError as te:
            raise augment_tool_error_with_skill_content(te, bp_warnings=None) from None
        except Exception as e:  # noqa: BLE001
            error = exception_to_structured_error(
                e,
                context={"action": action, "helper_type": helper_type},
                suggestions=[
                    "Check Home Assistant connection",
                    "Verify helper_id exists for update operations",
                    "Ensure required parameters are provided for the helper type",
                ],
                raise_error=False,
            )
            augment_error_dict_with_skill_content(error, bp_warnings=None)
            raise_tool_error(error)


async def _catalog_response(
    client: Any, helper_type: str, category: str | None, *, catalog: bool
) -> dict[str, Any]:
    if not catalog:
        refuse_without_catalog("category")
    try:
        catalog_response = await helper_catalog(client, helper_type, category)
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        exception_to_structured_error(
            e, context={"operation": "read Home Assistant's helper catalog"}
        )
    return catalog_response


def register_config_helper_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register Home Assistant helper configuration tools."""
    from ..transforms.component_helpers import ComponentHelperSchemaTransform

    register_tool_methods(mcp, HelperConfigTools(client))
    # Shows Core's helper fields when the component serves helper writes.
    mcp.add_transform(ComponentHelperSchemaTransform(client))
