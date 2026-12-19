"""Core's own ``repairs__get_issues`` answer, and a client on each route
(with and without the component), for the repairs of ``ha_get_overview`` and
``ha_get_system_health``."""

from __future__ import annotations

from typing import Any, cast

import pytest
from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm

from ha_mcp.client.rest_client import HomeAssistantClient


@pytest.fixture(params=["core_client", "component_core_client"])
def either_route(request: pytest.FixtureRequest) -> HomeAssistantClient:
    """The client without the component, then with it."""
    return cast(HomeAssistantClient, request.getfixturevalue(request.param))


async def cores_issues(
    hass: HomeAssistant, user: User, *, include_ignored: bool
) -> list[dict[str, Any]]:
    """Core's own ``repairs__get_issues`` answer, as Core's LLM API gives it to
    ``user``."""
    api = await llm.async_get_api(
        hass,
        llm.LLM_API_HOME_ASSISTANT,
        llm.LLMContext(
            platform="test",
            context=Context(user_id=user.id),
            language=hass.config.language,
            assistant="conversation",
            device_id=None,
        ),
    )
    answer = await api.async_call_tool(
        llm.ToolInput(
            tool_name="repairs__get_issues",
            tool_args={"include_ignored": include_ignored},
        )
    )
    assert not answer.error, answer.data
    return cast(list[dict[str, Any]], answer.data["issues"])
