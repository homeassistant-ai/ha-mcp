"""One config entry in full: its options, log level, subentries and diagnostics."""

import logging
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantCommandError,
)
from .component_config_entries import (
    SCRUB_DEGRADED_WARNING,
    ComponentEntries,
    fetch_config_entries,
)
from .config_entry_flow_introspect import abort_probe_flow
from .core_refusals import raise_core_refusal
from .diagnostics_helpers import fetch_integration_diagnostics
from .helpers import (
    exception_to_structured_error,
)
from .integration_entry_extras import attach_entry_extras
from .integration_schema import (
    attach_options_form,
    options_from_form_flow,
    options_unread_warning,
    redact_component_options,
)
from .integration_ws_commands import (
    attach_ws_commands,
)
from .no_component import no_component_only
from .util_helpers import add_log_level, get_logger_levels

logger = logging.getLogger(__name__)


@no_component_only
async def fetch_entry_options_with_status(
    client: Any, entry_id: str, *, quiet: bool = False
) -> tuple[dict[str, Any], bool]:
    """Read a config entry's ``options`` from its options flow's first form,
    and whether that read succeeded.

    Core serves no read of ``ConfigEntry.options`` over REST or WebSocket; the
    form carries each value in ``description.suggested_value`` (#1575). ``ok`` is
    ``False`` when the flow raised or did not open on a form; the flow is aborted
    afterwards. ``quiet=True`` logs failures at debug, for smart_search's fan-out.
    """
    log_probe_failure = logger.debug if quiet else logger.warning
    flow_id: str | None = None
    try:
        flow = await client.start_options_flow(entry_id)
        flow_id = flow.get("flow_id")
        flow_type = flow.get("type")
        if flow_type != "form":
            log_probe_failure(
                f"OptionsFlow for {entry_id} returned type={flow_type!r}, "
                f"not a form — cannot extract options"
            )
            return {}, False
        return options_from_form_flow(flow), True
    except Exception as exc:  # noqa: BLE001
        log_probe_failure(
            f"Failed to fetch options for {entry_id}: {type(exc).__name__}: {exc}"
        )
        return {}, False
    finally:
        if flow_id:
            await abort_probe_flow(client.abort_options_flow, flow_id, quiet=quiet)


SUBENTRY_EDIT_HINT = (
    "Create or reconfigure a subentry with ha_config_set_helper("
    'helper_type="config_subentry", entry_id=..., subentry_type=..., '
    "subentry_id=...)."
)


class EntryDetailMixin:
    """The single-entry reply of ``ha_get_integration``."""

    _client: Any

    async def _get_entry_detail_response(
        self,
        entry_id: str,
        *,
        include_options_form: bool,
        include_subentries: bool,
        include_diagnostics: bool,
        include_ws_commands: bool,
        device_id: str | None,
        fields_list: list[str] | None,
        truncate_bytes: int | None,
        diagnostics_data_path: str | None,
        data_offset_int: int,
        data_limit_int: int | None,
        include_related: bool,
        include_health: bool,
    ) -> dict[str, Any]:
        """Build the single-entry response, attaching diagnostics/commands when asked."""
        resp = await self._get_single_entry(
            entry_id, include_subentries=include_subentries
        )
        if include_options_form:
            await attach_options_form(self._client, resp)
        if include_diagnostics:
            resp["diagnostics"] = await fetch_integration_diagnostics(
                self._client,
                entry_id,
                device_id,
                domain=resp["entry"]["domain"],
                fields=fields_list,
                truncate_at_bytes=truncate_bytes,
                data_path=diagnostics_data_path,
                data_offset=data_offset_int,
                data_limit=data_limit_int,
            )
        if include_ws_commands:
            await attach_ws_commands(self._client, resp)
        await attach_entry_extras(
            self._client,
            resp,
            entry_id,
            include_related=include_related,
            include_health=include_health,
        )
        return resp

    async def _get_single_entry(
        self, entry_id: str, *, include_subentries: bool
    ) -> dict[str, Any]:
        """Fetch one config entry: the component's row, which carries its stored
        options, or Core's REST fragment without the component."""
        try:
            read = await fetch_config_entries(self._client, entry_id=entry_id)
            if read is not None:
                resp = self._component_entry(entry_id, read)
            else:
                resp = {
                    "success": True,
                    "entry_id": entry_id,
                    "entry": await self._client.get_config_entry(entry_id),
                }
            await self._attach_log_level(resp)
            await self._read_options(resp, from_component=read is not None)
            if include_subentries:
                subentries = await self._fetch_config_subentries(entry_id)
                resp["subentry_count"] = len(subentries)
                resp["subentries"] = subentries
                if subentries:
                    resp["subentries_note"] = SUBENTRY_EDIT_HINT
            return resp
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            exception_to_structured_error(
                e,
                context={"entry_id": entry_id},
                suggestions=[
                    (
                        "Use ha_get_integration() without entry_id to see all "
                        "config entries"
                    ),
                ],
            )
            return None  # unreachable: exception_to_structured_error raises

    @staticmethod
    def _component_entry(entry_id: str, read: ComponentEntries) -> dict[str, Any]:
        """The response from a component ``config_entries`` read: the row's Core
        fields with its stored ``options`` (resolved ``!secret`` values
        scrubbed), without the row's subentries."""
        if not read.rows:
            # An authoritative not-found, as Core's REST read raises it.
            raise HomeAssistantAPIError(
                f"Config entry not found: {entry_id}", status_code=404
            )
        entry = {k: v for k, v in read.rows[0].items() if k != "subentries"}
        resp: dict[str, Any] = {"success": True, "entry_id": entry_id, "entry": entry}
        if read.secret_scrub_degraded:
            resp["warnings"] = [SCRUB_DEGRADED_WARNING]
        return resp

    async def _attach_log_level(self, resp: dict[str, Any]) -> None:
        """The level Home Assistant reports, as the list rows carry it."""
        warnings: list[str] = []
        levels = await get_logger_levels(self._client, warnings)
        add_log_level(resp, resp["entry"].get("domain"), levels)
        if warnings:
            resp.setdefault("warnings", []).extend(warnings)

    async def _read_options(
        self, resp: dict[str, Any], *, from_component: bool
    ) -> None:
        """Settle ``entry["options"]``: the component's stored mapping, redacted
        under redact_secrets (#2157); without the component Core has no read of
        them, and none is tried through the options flow (#2987)."""
        entry, entry_id = resp["entry"], resp["entry_id"]
        if from_component:
            warnings = await redact_component_options(self._client, [entry], entry_id)
        else:
            warnings = [options_unread_warning(entry_id)]
        if warnings:
            resp.setdefault("warnings", []).extend(warnings)

    async def _fetch_config_subentries(self, entry_id: str) -> list[dict[str, Any]]:
        """Fetch config subentries for a detailed entry response."""
        try:
            rows: list[dict[str, Any]] = await self._client.list_config_subentries(
                entry_id
            )
        except HomeAssistantCommandError as refusal:
            raise_core_refusal(
                "Failed to list config subentries", refusal, {"entry_id": entry_id}
            )
        return rows
