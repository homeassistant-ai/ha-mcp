"""``ha_mcp_tools/frontend_text``: a tool says what the installed frontend says."""

from __future__ import annotations

from pathlib import Path

import hass_frontend
import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools.frontend_text import frontend_strings
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.frontend_text import frontend_text

_KEY = "ui.panel.lovelace.warning.entity_unavailable"


def _shipped(language: str) -> str:
    root = Path(hass_frontend.where())
    return frontend_strings(root, language, "lovelace")[_KEY]


@pytest.mark.parametrize("language", ["en", "de", "no-such-language"])
async def test_the_text_is_the_frontends_in_home_assistants_language(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, language: str
) -> None:
    """English where the frontend has no translation, as in the browser."""
    hass.config.language = language

    text = await frontend_text(component_core_client, _KEY, entity="light.lamp")

    assert text is not None
    assert text == _shipped(language).replace("{entity}", "light.lamp")
    assert "light.lamp" in text
    assert (text == _shipped("en").replace("{entity}", "light.lamp")) is (
        language != "de"
    )


async def test_a_text_the_frontend_lacks_is_an_error(
    component_core_client: HomeAssistantClient,
) -> None:
    with pytest.raises(ToolError) as refused:
        await frontend_text(
            component_core_client, "ui.panel.lovelace.gone", entity="light.lamp"
        )

    assert "ui.panel.lovelace.gone" in str(refused.value)
