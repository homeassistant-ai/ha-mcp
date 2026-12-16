"""Reading the Home Assistant token from the settings."""

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import Settings, reset_global_settings


async def test_a_token_file_ending_in_a_line_break_works(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOMEASSISTANT_URL", core_client.base_url)
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", f"{core_client.token}\n")
    reset_global_settings()
    client = HomeAssistantClient()
    try:
        assert (await client.get_config())["version"]
    finally:
        await client.close()


def test_a_blank_token_is_refused() -> None:
    with pytest.raises(ValueError, match="token must be provided"):
        Settings(HOMEASSISTANT_URL="http://ha.test:8123", HOMEASSISTANT_TOKEN=" \n")


@pytest.mark.parametrize("token", ["demo", "DEMO"])
def test_retired_demo_token_requires_new_credentials(token: str) -> None:
    with pytest.raises(
        ValueError, match="Set HOMEASSISTANT_URL and HOMEASSISTANT_TOKEN"
    ):
        Settings(
            _env_file=None,
            HOMEASSISTANT_URL="http://localhost:8123",
            HOMEASSISTANT_TOKEN=token,
        )
