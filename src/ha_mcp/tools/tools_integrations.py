"""
Integration management tools for Home Assistant MCP server.

This module provides tools to list, enable, disable and configure Home Assistant
integrations (config entries) via the REST and WebSocket APIs.
"""

import logging
from typing import Annotated, Any

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..errors import ErrorCode, create_error_response
from .auto_backup import with_auto_backup
from .coercion import JSON_STRING_COERCION
from .config_entry_backup import (
    resolve_config_entry_backup_domain,
)
from .config_entry_flow_errors import (
    reject_reconfigure_conflicts,
    reject_set_integration_mode_conflicts,
)
from .config_flows_in_progress import (
    flows_of_domain,
    read_flows_in_progress,
)
from .diagnostics_helpers import parse_diagnostics_fields
from .flow_catalog import refuse_without_catalog, search_integrations
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
    validate_identifier_not_empty,
)
from .integration_entry_detail import EntryDetailMixin
from .integration_entry_list import list_entries
from .integration_entry_settings import set_entry_settings_or_ignore
from .integration_entry_state import set_entry_enabled, set_log_level
from .integration_get_params import given_params, warn_unused
from .integration_set_flow import run_flow_mode, set_flow_target
from .integration_ws_commands import (
    reject_ws_command_conflicts,
    send_ws_command,
)
from .tool_hints import read_only_hints, write_hints

logger = logging.getLogger(__name__)


def _reject_log_persistence_without_level(
    log_persistence: str | None, log_level: str | None
) -> None:
    if log_persistence is not None and log_level is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "log_persistence applies only together with log_level",
                suggestions=[
                    (
                        "Example: ha_set_integration(domain='zha', "
                        "log_level='DEBUG', log_persistence='permanent')"
                    )
                ],
            )
        )


def _reject_stray_subentry_id(subentry_id: str | None) -> None:
    if subentry_id is not None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "subentry_id applies only with entry_settings here",
                suggestions=[
                    (
                        "Reconfigure a config subentry with ha_config_set_helper("
                        "helper_type='config_subentry', entry_id=..., "
                        "subentry_type=..., subentry_id=...)."
                    )
                ],
            )
        )


class IntegrationTools(EntryDetailMixin):
    """Integration management tools for Home Assistant."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @tool(
        name="ha_get_integration",
        tags={"Integrations"},
        annotations=read_only_hints("Get Integration", open_world=False),
    )
    @log_tool_usage
    async def ha_get_integration(
        self,
        entry_id: Annotated[
            str | None,
            Field(
                description="Config entry ID to get details for.",
                default=None,
            ),
        ] = None,
        query: Annotated[
            str | None,
            Field(
                description="catalog only: text to search for.",
                default=None,
            ),
        ] = None,
        domain: Annotated[
            str | None,
            Field(
                description="Filter by integration domain.",
                default=None,
            ),
        ] = None,
        integration_type: Annotated[
            str | None,
            Field(
                description="When listing, keep only entries whose integration "
                "has this integration_type (a field of its manifest), matched by "
                "Home Assistant itself, which does not reject an unknown type.",
                default=None,
            ),
        ] = None,
        include_options: Annotated[
            bool,
            Field(
                description="Include the options object for each entry. "
                "Automatically enabled when domain filter is set, and always "
                "on with entry_id. "
                "A helper created through a flow keeps its config here. "
                "Read through the ha_mcp_tools custom component; without "
                "it entries come back without options, and a warning says so.",
                default=False,
            ),
        ] = False,
        include_options_form: Annotated[
            bool,
            Field(
                description=(
                    "When entry_id is set, add options_form: the steps of the "
                    "entry's options flow as the integration declares them, read "
                    "without starting the flow; a warning says when only the "
                    "running flow has them. A helper with a form per type (template) returns them "
                    "all. A form that is built while the "
                    "flow runs is marked fields_depend_on_answers; "
                    "ha_set_integration(entry_id=...) without config shows it. "
                    "Needs the ha_mcp_tools custom component."
                ),
                default=False,
            ),
        ] = False,
        include_subentries: Annotated[
            bool,
            Field(
                description=(
                    "When entry_id is set, include config subentries for the integration "
                    "entry."
                ),
                default=False,
            ),
        ] = False,
        limit: Annotated[
            int,
            Field(
                default=50,
                ge=1,
                le=200,
                description="Max entries to return per page in list mode",
            ),
        ] = 50,
        offset: Annotated[
            int,
            Field(
                default=0,
                ge=0,
                description="Number of entries to skip for pagination",
            ),
        ] = 0,
        include_diagnostics: Annotated[
            bool,
            Field(
                description=(
                    "When entry_id is set, also fetch the integration's diagnostics "
                    "dump, the same JSON as the UI's 'Download diagnostics'. It can "
                    "be several MB: pair with diagnostics_fields or "
                    "diagnostics_truncate_at_bytes. When Home Assistant answers "
                    "404, handlers says which of config_entry and device the "
                    "integration can dump; without handlers, handlers_error says why."
                ),
                default=False,
            ),
        ] = False,
        include_ws_commands: Annotated[
            bool,
            Field(
                description=(
                    "When entry_id is set, also list the integration's own "
                    "'<domain>/' WebSocket commands (the API its panel uses, e.g. "
                    "KNX's knx/get_knx_project) under ws_commands, each with the "
                    "request schema Home Assistant registered for it. Send one "
                    "with ha_set_integration(entry_id=..., ws_command=...). "
                    "Needs the ha_mcp_tools custom component; without it a "
                    "warning says the list is unavailable."
                ),
                default=False,
            ),
        ] = False,
        device_id: Annotated[
            str | None,
            Field(
                description=(
                    "With include_diagnostics=True, return the device-scoped diagnostics "
                    "dump for this device instead of the full integration dump. Some "
                    "integrations only expose config-entry-level dumps."
                ),
                default=None,
            ),
        ] = None,
        diagnostics_fields: Annotated[
            list[str] | str | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Top-level keys to keep from the diagnostics data payload (e.g. "
                    "['home_assistant', 'issues']). Accepts a JSON list or comma-separated "
                    "string. Only applies when include_diagnostics=True and the data "
                    "payload is a dict. Unknown keys are dropped and listed under "
                    "omitted_fields."
                ),
                default=None,
            ),
        ] = None,
        diagnostics_truncate_at_bytes: Annotated[
            int | None,
            Field(
                description=(
                    "Byte cap on the serialized diagnostics payload (after "
                    "diagnostics_fields and diagnostics_data_path have been applied). On "
                    "hit, drops data and emits truncated=true, bytes_total, byte_cap, plus "
                    "available_fields (when the capped value is a dict). Recommended "
                    "starting point: 20000 bytes. Only applies when "
                    "include_diagnostics=True."
                ),
                default=None,
                ge=1,
            ),
        ] = None,
        diagnostics_data_path: Annotated[
            str | None,
            Field(
                description=(
                    "Dotted path into the diagnostics data sub-tree (e.g. '<list-valued "
                    "path>' for per-device records, 'home_assistant.version' for HA core "
                    "version; the exact key path varies by integration version). Walks into"
                    " the post-fields payload. Resolution failures replace data with null "
                    "and surface data_path_error. Only applies when "
                    "include_diagnostics=True."
                ),
                default=None,
            ),
        ] = None,
        diagnostics_data_offset: Annotated[
            int | None,
            Field(
                description=(
                    "Pagination start index for list-valued diagnostics_data_path results. "
                    "Ignored when diagnostics_data_path is unset, diagnostics_data_limit is"
                    " unset, or the resolved value is not a list. Only applies when "
                    "include_diagnostics=True."
                ),
                default=0,
                ge=0,
            ),
        ] = 0,
        diagnostics_data_limit: Annotated[
            int | None,
            Field(
                description=(
                    "Pagination window size for list-valued diagnostics_data_path results. "
                    "When set with a list-resolved path, swaps data for a pagination "
                    "envelope {path, items, offset, limit, total, has_more}. Default None "
                    "returns the full resolved value. Only applies when "
                    "include_diagnostics=True."
                ),
                default=None,
                ge=1,
            ),
        ] = None,
        catalog: Annotated[
            bool,
            Field(
                description=(
                    "Instead of configured entries, search what can be set up "
                    "through a config flow, with Home Assistant's own search. "
                    "Takes query, category and offset, and returns Home "
                    "Assistant's answer. Set an integration up with "
                    "ha_set_integration(domain=...), a helper with "
                    "ha_config_set_helper(helper_type=...); "
                    "ha_config_list_helpers('all', catalog=True) lists every "
                    "helper type. Needs the ha_mcp_tools custom component."
                ),
                default=False,
            ),
        ] = False,
        category: Annotated[
            str | None,
            Field(
                description=(
                    "catalog only: a Home Assistant integration category. Home "
                    "Assistant validates it."
                ),
                default=None,
            ),
        ] = None,
        include_flows: Annotated[
            bool,
            Field(
                description=(
                    "When listing, also return flows_in_progress: the config "
                    "flows Home Assistant has open that no user started, such "
                    "as discovered devices and re-authentication requests "
                    "(always on with entry_id, for that entry). domain filters "
                    "them to that integration. A discovered flow continues with "
                    "ha_set_integration(domain=<handler>, flow_id=...) or is "
                    "ignored with its ignore; a reauth flow continues with "
                    "entry_id=<context.entry_id> and flow_id."
                ),
                default=False,
            ),
        ] = False,
        include_related: Annotated[
            bool,
            Field(
                description=(
                    "When entry_id is set, add related: Home Assistant's "
                    "search/related answer for the entry, as its Related list "
                    "shows."
                ),
                default=False,
            ),
        ] = False,
        include_health: Annotated[
            bool,
            Field(
                description=(
                    "When entry_id is set, add health: the entry's rating from "
                    "the integration health dialog. "
                    "Rated by the installed frontend's own code, "
                    "which the HA-MCP component runs; without it a warning says so."
                ),
                default=False,
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Get integration (config entry) information with pagination.

        Without an entry_id: Lists all configured integrations with optional filters.
        With an entry_id: Returns that entry and the integration's manifest.

        WHEN NOT TO USE:
        - Changing an entry: ha_set_integration without config starts the flow
          and returns Home Assistant's step (the options form, or with
          reconfigure=True the reconfigure form). Config subentries are
          created and edited with
          ha_config_set_helper(helper_type="config_subentry").

        EXAMPLES:
        - Diagnostics dump, paged along a list-valued path: ha_get_integration(entry_id="abc123", include_diagnostics=True, diagnostics_data_path="<list-valued path>", diagnostics_data_limit=10, diagnostics_data_offset=20)
        - List template entries with their options: ha_get_integration(domain="template")
        - Integrations that can be set up: ha_get_integration(catalog=True, query="weather")
        - An entry's panel commands: ha_get_integration(entry_id="abc123", include_ws_commands=True)

        OPTIONS are the stored mapping as-is, so a field never set may be
        absent and a section's fields stay nested under the section key; values
        that match a ``secrets.yaml`` entry are returned as ``"**redacted**"``.
        With redact_secrets on, a value is redacted when a form the integration
        declares marks its field as a password. Where a form cannot be read
        without starting a flow, options no other form names are redacted too,
        and a warning says so; an entry with neither declared forms nor an
        options flow is returned as stored.

        ``config_flow_loaded: false`` on an entry (a disabled one, for example)
        means Home Assistant has not loaded the integration's config flow, so
        ``supports_options``, ``supports_reconfigure`` and
        ``supported_subentry_types`` are no answer.

        ``log_level`` is the level Home Assistant reports for the integration,
        with ``log_level_raw`` its number; both are absent when it reports
        none. Set one with ``ha_set_integration(domain=..., log_level=...)``.
        """
        given = given_params(self.ha_get_integration, locals())
        try:
            include_opts = include_options
            fields_list = parse_diagnostics_fields(diagnostics_fields)
            # Type-guard ``diagnostics_data_path`` here so a bad caller (dict /
            # list) surfaces as ``VALIDATION_INVALID_PARAMETER`` instead of
            # leaking as ``INTERNAL_ERROR`` from the resolver's ``.strip()``
            # downstream.
            if diagnostics_data_path is not None and not isinstance(
                diagnostics_data_path, str
            ):
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        "diagnostics_data_path must be a string, got "
                        f"{type(diagnostics_data_path).__name__}",
                        context={"parameter": "diagnostics_data_path"},
                    )
                )
            # Auto-enable options when domain filter is set. A blank domain is no
            # filter to Core, so it would list every entry.
            if domain is not None:
                validate_identifier_not_empty(domain, "domain")
                include_opts = True

            if catalog:
                found = await search_integrations(
                    self._client, query=query, category=category, offset=offset
                )
                warn_unused(found, "catalog", given)
                return found
            if query is not None or category is not None:
                refuse_without_catalog("category" if query is None else "query")
            # If entry_id provided, get specific config entry
            if entry_id is not None:
                resp = await self._get_entry_detail_response(
                    entry_id,
                    include_options_form=include_options_form,
                    include_subentries=include_subentries,
                    include_diagnostics=include_diagnostics,
                    include_ws_commands=include_ws_commands,
                    device_id=device_id,
                    fields_list=fields_list,
                    truncate_bytes=diagnostics_truncate_at_bytes,
                    diagnostics_data_path=diagnostics_data_path,
                    data_offset_int=diagnostics_data_offset or 0,
                    data_limit_int=diagnostics_data_limit,
                    include_related=include_related,
                    include_health=include_health,
                )
                warn_unused(resp, "entry", given)
                return resp

            # List mode - get all config entries
            result = await list_entries(
                self._client,
                domain,
                include_opts,
                limit,
                offset,
                integration_type=integration_type,
            )
            if include_flows:
                await self._attach_list_flows(result, domain)
            warn_unused(result, "list", given)
            return result

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"Failed to get integrations: {e}")
            exception_to_structured_error(
                e,
                suggestions=[
                    "Check the Home Assistant connection",
                    "Ensure your token has sufficient permissions",
                ],
            )
            return None  # unreachable: exception_to_structured_error raises

    async def _attach_list_flows(
        self, result: dict[str, Any], domain: str | None
    ) -> None:
        warnings: list[str] = []
        flows = await read_flows_in_progress(self._client, warnings)
        if flows is None:
            result.setdefault("warnings", []).extend(warnings)
            return
        result["flows_in_progress"] = flows_of_domain(
            flows, domain.strip().lower() if domain else None
        )

    @tool(
        name="ha_set_integration",
        tags={"Integrations"},
        annotations=write_hints(
            "Set Integration", destructive=True, idempotent=False, open_world=False
        ),
    )
    @with_auto_backup(
        domain="integration",
        id_param="entry_id",
        domain_resolver=resolve_config_entry_backup_domain,
        # A ws_command changes the integration's own storage, and entry
        # settings change what the snapshot does not hold. Any other flow call can save, since Core runs
        # the step when a flow opens and on a re-read; an abort cannot.
        skip_fn=lambda kwargs: (
            bool(kwargs.get("abort"))
            or kwargs.get("log_level") is not None
            or kwargs.get("ws_command") is not None
            or kwargs.get("entry_settings") is not None
        ),
    )
    @log_tool_usage
    async def ha_set_integration(
        self,
        entry_id: Annotated[
            str | None,
            Field(
                description=("Config entry ID of an existing integration."),
                default=None,
            ),
        ] = None,
        enabled: Annotated[
            bool | None,
            Field(
                description=(
                    "True to enable, False to disable the entry. Mutually "
                    "exclusive with 'domain' and 'config'."
                ),
                default=None,
            ),
        ] = None,
        domain: Annotated[
            str | None,
            Field(
                description=(
                    "Integration domain to add (e.g. 'workday', 'local_calendar')."
                ),
                default=None,
            ),
        ] = None,
        config: Annotated[
            dict[str, Any] | list[dict[str, Any]] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "The values for the form the flow is at; a list answers "
                    "that form and the ones after it, one object per form in "
                    "order. Without flow_id it answers the new flow's first "
                    "form (after menu_choice, when the flow opens with a "
                    "menu). Home Assistant validates each answer. On an "
                    "existing entry (options, reconfigure) a field you omit "
                    "keeps its current value, and a field set to null is "
                    "left empty."
                ),
                default=None,
            ),
        ] = None,
        reconfigure: Annotated[
            bool,
            Field(
                default=False,
                description=(
                    "With entry_id: the entry's reconfigure flow (its "
                    "connection settings) instead of its options flow. Pass it "
                    "on every call of that flow."
                ),
            ),
        ] = False,
        log_level: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Set the integration's log level, like the integration "
                    "page's Enable/Disable debug logging: pass the integration "
                    "with 'domain' (no config flow runs) or 'entry_id', and "
                    "no other mode's parameters (log_persistence may accompany "
                    "it). A level of Home Assistant's logger (e.g. DEBUG, "
                    "INFO, WARNING); Home Assistant validates it. Lasts "
                    "through the next restart unless log_persistence says "
                    "otherwise. DEFAULT clears the override: the integration "
                    "then logs at the inherited default level, and a level set "
                    "for it in configuration.yaml returns only after a restart."
                ),
            ),
        ] = None,
        log_persistence: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Only with log_level: how long Home Assistant keeps the "
                    "level. 'once' (default) through the next restart, "
                    "'permanent' after every restart until changed, 'none' "
                    "until the next restart. Home Assistant validates the value."
                ),
            ),
        ] = None,
        menu_choice: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "The option to pick at a menu step: with flow_id the "
                    "menu the flow is at, without it the menu a new flow "
                    "opens with. Refused when the step is not a menu or does "
                    "not offer the option."
                ),
            ),
        ] = None,
        subentry_id: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "With entry_id and entry_settings: the subentry whose "
                    "settings to change."
                ),
            ),
        ] = None,
        flow_id: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Continue an open flow: the flow_id a previous call returned, "
                    "with the same domain or entry_id (and reconfigure=True for "
                    "a reconfigure flow); a discovered flow's flow_id "
                    "(ha_get_integration(include_flows=True)) with its handler "
                    "as domain; or a reauth flow's flow_id with that entry's "
                    "entry_id. With config or menu_choice it answers the step; "
                    "alone it returns the step again."
                ),
            ),
        ] = None,
        abort: Annotated[
            bool,
            Field(
                default=False,
                description=(
                    "With flow_id: end the open flow without saving. A flow "
                    "Home Assistant no longer has, or one opened for another "
                    "target, is an error."
                ),
            ),
        ] = False,
        ws_command: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "With entry_id: one of the integration's own '<domain>/' "
                    "WebSocket commands to send, as its panel in the HA UI "
                    "does (e.g. 'knx/get_knx_project'). Its result is "
                    "returned under result, the events it sends on its id "
                    "under events (see ws_listen); afterwards its subscription "
                    "is closed. A ws_data entry_id other than entry_id is refused."
                ),
            ),
        ] = None,
        ws_data: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "The ws_command's arguments, without 'type', 'id' and keys "
                    "starting with '_'. Home Assistant checks them against "
                    "the command's registered schema and returns its error on a mismatch."
                ),
            ),
        ] = None,
        ws_listen: Annotated[
            float,
            Field(
                default=0,
                ge=0,
                le=600,
                description=(
                    "Seconds to keep collecting the ws_command's events after "
                    "its answer, e.g. inclusion progress or statistics. Events "
                    "sent before the answer are always returned."
                ),
            ),
        ] = 0,
        ws_timeout: Annotated[
            float | None,
            Field(
                default=None,
                ge=1,
                le=600,
                description=(
                    "Seconds to wait for the ws_command's answer (default 30). "
                    "One that answers once its work is done can need minutes; "
                    "a change with no answer in time is reported as unverified."
                ),
            ),
        ] = None,
        confirm: Annotated[
            bool,
            Field(
                default=False,
                description=(
                    "Must be true for a ws_command that removes a device, group, "
                    "link or dataset, resets or restores a controller, "
                    "or moves the network (the list ha_manage_radio gates); "
                    "such a command is refused without it."
                ),
            ),
        ] = False,
        ignore: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "With domain and a discovered flow's flow_id: ignore the "
                    "flow, as the Integrations page's Ignore does, and keep an "
                    "ignored entry with this title (the page uses the "
                    "discovery's name, from its context.title_placeholders). "
                    "Removing that entry with ha_remove_helpers_integrations "
                    "lets the device be discovered again."
                ),
            ),
        ] = None,
        entry_settings: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                default=None,
                description=(
                    "The entry's own settings, sent as given to Home Assistant, "
                    "which validates them: 'title' (rename), "
                    "'pref_disable_polling', 'pref_disable_new_entities'; a "
                    "subentry's: 'title'. Changing polling reloads a loaded "
                    "entry, and require_restart says whether the reload could "
                    "not finish."
                ),
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Manage an integration (config entry): enable/disable, add, update options, reconfigure, or send its own commands.

        Modes (pick one):
        - Enable/disable: entry_id + enabled.
        - Add integration: domain (+ menu_choice, + config): the domain's
          config flow.
        - Update options: entry_id (+ menu_choice, + config): the entry's
          options flow (the HA UI's "Configure").
        - Reconfigure: entry_id + reconfigure=True: the entry's reconfigure
          flow (connection settings such as host, port, credentials).
        - Re-authenticate: entry_id + the reauth flow's flow_id
          (ha_get_integration(entry_id=...) lists it in flows_in_progress).
        - Log level: log_level + domain (or entry_id); read it back with
          ha_get_integration's log_level.
        - Integration command: entry_id + ws_command (+ ws_data, ws_listen,
          ws_timeout, confirm): what the integration's panel sends (KNX
          project, entities, telegrams). Home Assistant marks none of these
          commands as read-only, so a read such as knx/get_knx_project goes
          through this tool too.
        - Entry settings: entry_id (+ subentry_id) + entry_settings.
        - Discovered flow: domain + flow_id, as a setup flow; + ignore to
          ignore it.

        Flows run one step per call, as the HA UI's dialog runs them: a call
        returns Home Assistant's step with its flow_id, whatever its type (a
        form with its fields, a menu, a progress step, or the end of the
        flow). Answer with flow_id and config (a form) or menu_choice (a
        menu). What Home Assistant refuses is an error with its text, and the
        flow stays open to correct it.

        WHEN NOT TO USE:
        - Helpers (template, group, utility_meter, ...): use
          ha_config_set_helper. `otp` is the user's to set up in the HA UI: its
          secret is a credential enrolled in an authenticator app; do not create it.
        - Config subentries: create and reconfigure them with
          ha_config_set_helper(helper_type="config_subentry").
        - Removing an entry: use ha_remove_helpers_integrations.
        - ha-mcp's own ha_mcp_tools entries are refused: manage them in the HA
          UI, or (server settings, developer mode on) with
          ha_dev_manage_mcp_server.

        Use ha_get_integration() to find entry IDs; its supports_options and
        supports_reconfigure say which flows an entry has unless it carries
        config_flow_loaded: false (none is started for an entry with source
        "ignore"), and
        ha_get_integration(entry_id=..., include_ws_commands=True) lists the
        commands ws_command accepts with their schemas.

        Caveats: adding an integration runs its config flow exactly as the HA
        UI would (may pair devices, scan the network, create entities).
        Reconfigure edits the settings a live integration connects with: a
        wrong host or credential takes it offline, and there is no automatic
        rollback. A reconfigure or reauth flow that ends reports the entry's
        state after the reload Home Assistant runs (entry_state) and whether
        the entry changed (entry_updated); both are read through the
        ha_mcp_tools component.

        EXAMPLES:
        - Add: ha_set_integration(domain="local_calendar", config={"calendar_name": "Chores"})
        - Add in two steps: ha_set_integration(domain="knx", config={"connection_type": "routing"}) returns the routing form and flow_id, then ha_set_integration(domain="knx", flow_id="...", config={})
        - Answer a menu: ha_set_integration(domain="...", flow_id="...", menu_choice="<one of menu_options>")
        - See the setup form first: ha_set_integration(domain="workday")
        - Update options: ha_set_integration(entry_id="abc123", config={"scan_interval": 30})
        - Reconfigure: ha_set_integration(entry_id="abc123", reconfigure=True), then ha_set_integration(entry_id="abc123", reconfigure=True, flow_id="...", config={"host": "10.0.0.5"})
        - Cancel a flow: ha_set_integration(domain="knx", flow_id="...", abort=True)
        - Debug logging: ha_set_integration(domain="zha", log_level="DEBUG"), then log_level="DEFAULT" to stop
        - KNX project: ha_set_integration(entry_id="abc123", ws_command="knx/get_knx_project")
        - Rename, stop polling: ha_set_integration(entry_id="abc123", entry_settings={"title": "Garage", "pref_disable_polling": True})
        - Ignore a discovered device: ha_set_integration(domain="matter", flow_id="...", ignore="Matter")
        """
        try:
            _reject_log_persistence_without_level(log_persistence, log_level)
            reject_reconfigure_conflicts(reconfigure, domain, enabled)
            flow_args = {
                "flow_id": flow_id,
                "menu_choice": menu_choice,
                "abort": abort or None,
            }
            if entry_settings is not None or ignore is not None:
                return await set_entry_settings_or_ignore(
                    self._client,
                    entry_id=entry_id,
                    subentry_id=subentry_id,
                    domain=domain,
                    flow_id=flow_id,
                    entry_settings=entry_settings,
                    ignore=ignore,
                    others={
                        "enabled": enabled is not None,
                        "config": config is not None,
                        "reconfigure": reconfigure,
                        "log_level": log_level,
                        "ws_command": ws_command,
                        "ws_data": ws_data is not None,
                        "ws_listen": ws_listen,
                        "ws_timeout": ws_timeout,
                        "confirm": confirm,
                        "menu_choice": menu_choice,
                        "abort": abort,
                    },
                )
            if (
                ws_command is not None
                or ws_data is not None
                or ws_timeout is not None
                or ws_listen
                or confirm
            ):
                reject_ws_command_conflicts(
                    entry_id,
                    ws_command,
                    domain=domain,
                    enabled=enabled,
                    config=config,
                    log_level=log_level,
                    subentry_id=subentry_id,
                    reconfigure=reconfigure or None,
                    **flow_args,
                )
                return await send_ws_command(
                    self._client,
                    validate_identifier_not_empty(entry_id, "entry_id"),
                    validate_identifier_not_empty(ws_command, "ws_command"),
                    ws_data,
                    listen=ws_listen,
                    timeout=ws_timeout,
                    confirm=confirm,
                )
            _reject_stray_subentry_id(subentry_id)
            if log_level is not None:
                return await set_log_level(
                    self._client,
                    entry_id,
                    domain,
                    log_level,
                    other_modes=config is not None
                    or enabled is not None
                    or reconfigure
                    or any(v is not None for v in flow_args.values()),
                    persistence=log_persistence,
                )
            reject_set_integration_mode_conflicts(
                entry_id,
                domain,
                enabled,
                config,
                flow_args=[name for name, value in flow_args.items() if value],
            )
            if enabled is not None:
                return await set_entry_enabled(
                    self._client,
                    validate_identifier_not_empty(entry_id, "entry_id"),
                    enabled,
                )
            target = await set_flow_target(
                self._client,
                domain=domain,
                entry_id=entry_id,
                reconfigure=reconfigure,
                flow_id=flow_id,
            )
            return await run_flow_mode(
                self._client,
                target,
                flow_id=flow_id,
                config=config,
                menu_choice=menu_choice,
                abort=abort,
            )

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"Failed to set integration: {e}")
            error_context = self._set_integration_error_context(entry_id, domain)
            exception_to_structured_error(
                e,
                context=error_context,
                suggestions=[
                    (
                        "Verify the integration domain is spelled correctly and "
                        "is installed (custom integrations must be installed "
                        "before a config flow can start)"
                    ),
                ]
                if domain is not None
                else [
                    "Use ha_get_integration() to find valid config entry IDs",
                ],
            )
            return None  # unreachable: exception_to_structured_error raises

    @staticmethod
    def _set_integration_error_context(
        entry_id: str | None, domain: str | None
    ) -> dict[str, Any]:
        """Build the error-context dict for ha_set_integration failures."""
        error_context: dict[str, Any] = {}
        if entry_id is not None:
            error_context["entry_id"] = entry_id
        if domain is not None:
            error_context["domain"] = domain
        return error_context


def register_integration_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register integration management tools with the MCP server."""
    register_tool_methods(mcp, IntegrationTools(client))
