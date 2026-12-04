"""A Home Assistant Cloud login for tests that need the cloud integration logged in."""

from __future__ import annotations

from typing import Any

import jwt
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component


async def log_in_to_nabu_casa(
    hass: HomeAssistant, hass_storage: dict[str, Any], url: str
) -> None:
    """Home Assistant Cloud set up and logged in, with remote access on ``url``.

    The stored preferences are an install that turned remote access on
    earlier; the login is the account token Core's cloud tests use. Nothing
    connects to Nabu Casa's servers.
    """
    from homeassistant.components.cloud import const
    from homeassistant.components.cloud.prefs import (
        STORAGE_KEY,
        STORAGE_VERSION,
        STORAGE_VERSION_MINOR,
    )

    hass_storage[STORAGE_KEY] = {
        "version": STORAGE_VERSION,
        "minor_version": STORAGE_VERSION_MINOR,
        "key": STORAGE_KEY,
        "data": {
            const.PREF_ALEXA_DEFAULT_EXPOSE: [],
            const.PREF_ALEXA_ENTITY_CONFIGS: {},
            const.PREF_ALEXA_SETTINGS_VERSION: 4,
            const.PREF_CLOUD_USER: None,
            const.PREF_CLOUDHOOKS: {},
            const.PREF_ENABLE_ALEXA: False,
            const.PREF_ENABLE_GOOGLE: False,
            const.PREF_ENABLE_REMOTE: True,
            const.PREF_ENABLE_CLOUD_ICE_SERVERS: False,
            const.PREF_GOOGLE_CONNECTED: False,
            const.PREF_GOOGLE_DEFAULT_EXPOSE: [],
            const.PREF_GOOGLE_ENTITY_CONFIGS: {},
            const.PREF_GOOGLE_SETTINGS_VERSION: 4,
            const.PREF_GOOGLE_LOCAL_WEBHOOK_ID: "google_webhook",
            const.PREF_INSTANCE_ID: "instance",
            const.PREF_GOOGLE_SECURE_DEVICES_PIN: None,
            const.PREF_ONBOARDED_ITEMS: [],
            const.PREF_ONBOARDING_POSTPONED_UNTIL: None,
            const.PREF_REMOTE_DOMAIN: url.removeprefix("https://"),
            const.PREF_REMOTE_ALLOW_REMOTE_ENABLE: True,
            const.PREF_USERNAME: "user@example.com",
        },
    }
    assert await async_setup_component(hass, "cloud", {"cloud": {}})
    hass.data[const.DATA_CLOUD].id_token = jwt.encode(
        {"email": "user@example.com", "custom:sub-exp": "2099-01-01"},
        "an-unverified-signing-key-of-32-bytes",
    )
