"""Repair flows for the HA-MCP integration."""

from __future__ import annotations

from typing import Any, get_args

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant

from . import server_credentials, store_records
from .const import (
    DATA_ADMIN_TOKEN,
    DATA_REINSTALL_REQUESTED,
    ISSUE_LEGACY_OAUTH_RESTART,
    ISSUE_PACKAGE_FAILED,
    ISSUE_RESTART_NEEDED,
    ISSUE_STORE_RECORDS_CONFLICT,
    ISSUE_TOKEN_NEEDED,
)

# The token field shares its name with the entry.data key it fills.
_ADMIN_TOKEN = DATA_ADMIN_TOKEN


class RestartRepairFlow(RepairsFlow):
    """Restart Home Assistant: applies a legacy OAuth change, or settles a
    package replaced under the in-process server (#3335)."""

    def __init__(self, detail: str = "") -> None:
        """Remember the failure to show, if the repair names one."""
        self._detail = detail

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Open the restart confirmation step."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Restart Home Assistant after the user confirms the repair."""
        if user_input is not None:
            # Wait for HA to validate the config and schedule the restart. If the
            # service rejects the request, the exception prevents flow completion
            # and the repair remains registered. The next startup independently
            # re-evaluates whether the OAuth change is still pending.
            await self.hass.services.async_call(
                "homeassistant",
                "restart",
                {},
                blocking=True,
            )
            return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"detail": self._detail} if self._detail else None,
        )


class StoreRecordsRepairFlow(RepairsFlow):
    """Forget the duplicate store record so the kept one can update (#2993)."""

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Open the confirmation step."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Keep the main repository's record and forget the other one."""
        records = store_records.conflicting_records(self.hass)
        if records is None:
            return self.async_abort(reason="store_unavailable")
        if not records:
            # The store came back clean after the check last looked (a manual
            # fix, or a store that loaded late); the card has nothing to do.
            store_records.async_clear_store_records_issue(self.hass)
            return self.async_abort(reason="already_resolved")
        if user_input is not None:
            await store_records.async_resolve_store_records(self.hass)
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "records": " and ".join(records),
                "keep": store_records.MAIN_REPOSITORY,
            },
        )


class ServerTokenRepairFlow(RepairsFlow):
    """Take a replacement administrator token for the in-process server (#2427)."""

    def __init__(self, entry_id: str, reason: str = "") -> None:
        """Remember which server entry the token is for, and why it was refused."""
        self._entry_id = entry_id
        self._reason = reason

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Open the token step."""
        return await self.async_step_token()

    async def async_step_token(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Store a working token and restart the server with it."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        errors: dict[str, str] = {}
        if user_input is None and self._reason in get_args(
            server_credentials.TokenProblem
        ):
            # Say why the stored token stopped working before asking for another.
            errors[_ADMIN_TOKEN] = self._reason
        if user_input is not None:
            fields = server_credentials.credential_fields(user_input, _ADMIN_TOKEN)
            try:
                token, issued = await server_credentials.async_credential_from_input(
                    self.hass, **fields
                )
            except server_credentials.CredentialRefused as err:
                errors[server_credentials.error_field(fields, _ADMIN_TOKEN)] = (
                    err.reason
                )
            else:
                self.hass.config_entries.async_update_entry(
                    entry,
                    data=server_credentials.adopt_admin_token(
                        self.hass, entry.data, token, issued
                    ),
                )
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="token",
            data_schema=vol.Schema(
                server_credentials.credential_schema(
                    vol, _ADMIN_TOKEN, user_input or {}
                )
            ),
            errors=errors,
        )


class ServerPackageRepairFlow(RepairsFlow):
    """Reinstall the in-process server, and any outdated dependency (#2427).

    Home Assistant installs the pinned server once and only checks its version
    afterwards, so a dependency another integration downgraded stays broken
    until something reinstalls the server. The failed import left the broken
    module loaded in this process, so the reinstall runs on a fresh start.
    """

    def __init__(self, entry_id: str, detail: str) -> None:
        """Remember the server entry and the failure to show."""
        self._entry_id = entry_id
        self._detail = detail

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Open the confirmation step."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Request the reinstall, then restart Home Assistant to run it."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        if self.hass.config.skip_pip:
            return self.async_abort(reason="externally_managed")
        if user_input is not None:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, DATA_REINSTALL_REQUESTED: True}
            )
            # As in the legacy OAuth repair: a rejected restart raises, and
            # the repair stays open.
            await self.hass.services.async_call(
                "homeassistant", "restart", {}, blocking=True
            )
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"detail": self._detail},
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, Any] | None,
) -> RepairsFlow:
    """Create the fix flow for one of this integration's fixable repairs."""
    data = data or {}
    if issue_id == ISSUE_TOKEN_NEEDED:
        return ServerTokenRepairFlow(
            str(data.get("entry_id", "")), str(data.get("reason", ""))
        )
    if issue_id == ISSUE_PACKAGE_FAILED:
        return ServerPackageRepairFlow(
            str(data.get("entry_id", "")), str(data.get("detail", ""))
        )
    if issue_id == ISSUE_LEGACY_OAUTH_RESTART:
        return RestartRepairFlow()
    if issue_id == ISSUE_RESTART_NEEDED:
        return RestartRepairFlow(str(data.get("detail", "")))
    if issue_id == ISSUE_STORE_RECORDS_CONFLICT:
        return StoreRecordsRepairFlow()
    raise ValueError(f"no fix flow for repair issue {issue_id!r}")
