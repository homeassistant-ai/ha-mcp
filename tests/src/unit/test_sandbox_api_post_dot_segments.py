"""Another spelling of a path cannot carry a Code Mode ``api_post`` past its blocklists.

httpx drops ``.`` segments when it joins the endpoint to the ``/api`` base URL,
and Core's router decodes ``%73`` to ``s``, so ``./states/...`` and
``%73tates/...`` would reach the blocked ``states/`` route; a spy on the client
proves a refused call is never sent.
"""

from unittest.mock import patch

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient

from ._code_mode import run_custom_tool


@pytest.mark.parametrize(
    "endpoint", ["./states/sensor.ghost", "states/%2e/sensor.ghost"]
)
async def test_a_dot_segment_cannot_reach_a_blocked_route(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
) -> None:
    """Code Mode cannot create a ghost entity by adding a ``.`` segment."""
    with patch.object(
        core_client, "guarded_request", wraps=core_client.guarded_request
    ) as sent:
        result = await run_custom_tool(
            core_client, monkeypatch, f"await api_post({endpoint!r}, {{'state': 'on'}})"
        )
    assert "path segments" in result.get("error", "")
    sent.assert_not_awaited()


async def test_a_dot_in_a_query_value_is_not_a_path_segment(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the path is checked: a query value may hold ``/./``."""
    with patch.object(
        core_client, "guarded_request", wraps=core_client.guarded_request
    ) as sent:
        result = await run_custom_tool(
            core_client,
            monkeypatch,
            "await api_post('events/zzz_probe?source=/./', {})",
        )
    sent.assert_awaited_once()
    assert "path segments" not in str(result)


async def test_an_encoded_prefix_cannot_reach_a_blocked_route(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Code Mode cannot create a ghost entity by percent-encoding ``states``."""
    with patch.object(
        core_client, "guarded_request", wraps=core_client.guarded_request
    ) as sent:
        result = await run_custom_tool(
            core_client,
            monkeypatch,
            "await api_post('%73tates/sensor.ghost', {'state': 'on'})",
        )
    assert "blocked from the sandbox" in result.get("error", "")
    sent.assert_not_awaited()
