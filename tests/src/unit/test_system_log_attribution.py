"""System log entries retain their integration and both measures of frequency."""

import logging
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_logs import LogTools

from ._log_tool_calls import call_kwargs, set_up_core_logs


async def test_repeated_warning_counts_as_one_row_and_two_occurrences(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_core_logs(hass)
    for _ in range(2):
        logging.getLogger("homeassistant.components.logger.test").warning(
            "repeated warning"
        )
    with patch.object(
        component_core_client,
        "run_ws_command",
        AsyncMock(wraps=component_core_client.run_ws_command),
    ) as sent:
        result = await LogTools(component_core_client).get_logs(
            **call_kwargs(
                source="system", integration="logger", search="repeated warning"
            )
        )
    assert result["entries"][0]["integrations"] == ["logger"]
    assert result["integration_counts"]["logger"] == {"rows": 1, "occurrences": 2}
    assert all(
        call.args[0]["type"] != "system_log/list" for call in sent.await_args_list
    )


async def test_an_entry_is_listed_under_the_integration_whose_file_logged_it(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
) -> None:
    """A library's logger names no integration; the file it was called from
    does, and the entry is found under that integration right after a start."""
    await set_up_core_logs(hass)
    await hass.services.async_call(
        "system_log",
        "write",
        {"message": "from a library", "logger": "some.library"},
        blocking=True,
    )

    result = await LogTools(component_core_client).get_logs(
        **call_kwargs(source="system", integration="system_log")
    )

    assert [row["message"] for row in result["entries"]] == [["from a library"]]
    assert result["entries"][0]["integrations"] == ["system_log"]
    assert not result.get("warnings")


async def test_each_row_of_one_read_gets_its_own_integration(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
) -> None:
    await set_up_core_logs(hass)
    library = logging.getLogger("some.library")
    library.warning("first of no integration")
    await hass.services.async_call(
        "system_log",
        "write",
        {"message": "from system_log", "logger": library.name},
        blocking=True,
    )
    logging.getLogger("homeassistant.components.group").warning("from group")
    library.warning("last of no integration")
    await hass.async_block_till_done()

    result = await LogTools(component_core_client).get_logs(
        **call_kwargs(source="system")
    )

    assert [(row["message"][0], row["integrations"]) for row in result["entries"]] == [
        ("last of no integration", []),
        ("from group", ["group"]),
        ("from system_log", ["system_log"]),
        ("first of no integration", []),
    ]
