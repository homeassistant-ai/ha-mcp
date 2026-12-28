"""Startup prerequisites and administrator credential lifecycle."""

from __future__ import annotations

import re
from datetime import timedelta
from unittest.mock import Mock

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry, MockUser

from custom_components.ha_mcp_tools import bundled_server
from custom_components.ha_mcp_tools import embedded_server as es
from custom_components.ha_mcp_tools.const import (
    CONF_ENTRY_TYPE,
    DATA_ADMIN_TOKEN,
    DATA_REFRESH_TOKEN_ID,
    DATA_SERVER_USER_ID,
    DOMAIN,
    ENTRY_TYPE_SERVER,
    MIN_EMBEDDED_HOME_ASSISTANT_VERSION,
)
from custom_components.ha_mcp_tools.native_bundle import NativeCacheBusy

from .._embedded_server_core import embedded_server_env as embedded_server_env
from .._embedded_server_core import import_hook as import_hook
from .._embedded_server_core import (
    issue_admin_token,
    new_manager,
)

# Every test here needs the stand-in; the tests that start a real worker also need sockets.
pytestmark = [pytest.mark.usefixtures("embedded_server_env"), pytest.mark.loop_debug]

# -- what a start refuses before it touches anything, and the credential (#2427) --


@pytest.fixture
def prepare_server_spy(monkeypatch):
    prepare = Mock(wraps=es.prepare_server)
    monkeypatch.setattr(es, "prepare_server", prepare)
    return prepare


async def test_a_start_without_a_secret_path_fails_before_anything_else(
    hass: HomeAssistant,
    prepare_server_spy: Mock,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ENTRY_TYPE: ENTRY_TYPE_SERVER})
    entry.add_to_hass(hass)

    with pytest.raises(es.EmbeddedServerError, match="secret path missing"):
        await es.EmbeddedServerManager(hass, entry).async_start()
    prepare_server_spy.assert_not_called()


@pytest.mark.parametrize(
    ("version", "message"),
    [
        (
            "2026.11.3",
            rf"requires Home Assistant {re.escape(MIN_EMBEDDED_HOME_ASSISTANT_VERSION)} or newer",
        ),
        ("custom-build", "could not determine whether Home Assistant custom-build"),
    ],
    ids=["too old", "not a version"],
)
async def test_an_unsupported_home_assistant_is_refused_before_the_install(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    message: str,
    prepare_server_spy: Mock,
) -> None:
    monkeypatch.setattr(es, "HA_VERSION", version)
    mgr, _entry = await new_manager(hass)

    with pytest.raises(es.EmbeddedServerError, match=message) as err:
        await mgr.async_start()

    # Not "package": that repair offers a reinstall, which cannot fix this.
    assert err.value.kind == "start"
    prepare_server_spy.assert_not_called()


async def test_a_missing_credential_asks_for_one_and_creates_no_account(
    hass: HomeAssistant,
) -> None:
    """Older releases created an administrator here; none is created now."""
    users = len(await hass.auth.async_get_users())
    mgr, _entry = await new_manager(hass)

    with pytest.raises(es.EmbeddedServerError) as err:
        await mgr.async_start()

    assert err.value.kind == "token"
    assert len(await hass.auth.async_get_users()) == users


async def test_removing_the_entry_deletes_the_account_an_older_release_created(
    hass: HomeAssistant, hass_owner_user: MockUser
) -> None:
    user = await hass.auth.async_create_user(
        "HA-MCP server", group_ids=[GROUP_ID_ADMIN]
    )
    refresh_token = await hass.auth.async_create_refresh_token(
        user,
        client_name="HA-MCP",
        token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
        access_token_expiration=timedelta(days=365),
    )
    mgr, entry = await new_manager(
        hass,
        data={DATA_SERVER_USER_ID: user.id, DATA_REFRESH_TOKEN_ID: refresh_token.id},
    )
    stored = dict(entry.data)

    await mgr.async_revoke_credentials()

    assert await hass.auth.async_get_user(user.id) is None
    assert hass.auth.async_get_refresh_token(refresh_token.id) is None
    # Home Assistant removed the entry first; writing to it would raise.
    assert dict(entry.data) == stored


async def test_removing_the_entry_leaves_a_pasted_token_valid(
    hass: HomeAssistant,
) -> None:
    """A token the user pasted belongs to them, who revokes it in their profile."""
    token = await issue_admin_token(hass)
    mgr, _entry = await new_manager(hass, data={DATA_ADMIN_TOKEN: token})

    await mgr.async_revoke_credentials()

    assert hass.auth.async_validate_access_token(token) is not None


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        # Another Core process holds the cache: retry, nothing is damaged.
        (NativeCacheBusy("The native cache is busy"), "start"),
        # The Marketplace replaced the files under a running Core.
        (bundled_server.LoadedVersionMismatch("stale component"), "restart"),
        # Nowhere to unpack: redownloading cannot help.
        (bundled_server.BundleStorageError("No space left on device"), "storage"),
        (ImportError("Could not read server.whl"), "package"),
    ],
)
async def test_a_bundle_that_cannot_load_files_the_repair_for_its_cause(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    failure: ImportError,
    kind: str,
) -> None:
    monkeypatch.setattr(es, "prepare_server", Mock(side_effect=failure))
    mgr, _entry = await new_manager(hass, token=True)

    with pytest.raises(es.EmbeddedServerError) as err:
        await mgr.async_start()

    assert err.value.kind == kind
    assert str(failure) in str(err.value)
