"""System log entries retain their integration and both measures of frequency."""

import logging
import time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import card_definitions as cd
from custom_components.ha_mcp_tools.page_host import PageReader, shared_page
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_logs import LogTools

from ._card_definitions_core import fresh_card_state as fresh_card_state
from ._log_tool_calls import call_kwargs, set_up_core_logs

# A read of the system log starts the frontend index, which is kept per process.
pytestmark = pytest.mark.usefixtures("fresh_card_state")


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
    """The frontend's Logs page names it from the file when the logger does not.

    Its code is indexed in the background after a start, when logs matter most:
    that read answers at once and says what is missing.
    """
    await set_up_core_logs(hass)
    await hass.services.async_call(
        "system_log",
        "write",
        {"message": "from a library", "logger": "some.library"},
        blocking=True,
    )
    tools = LogTools(component_core_client)

    early = await tools.get_logs(**call_kwargs(source="system"))
    assert [row["message"] for row in early["entries"]] == [["from a library"]]
    assert "still being read" in early["warnings"][0]

    assert await cd.async_get_definitions(hass) is not None
    result = await tools.get_logs(
        **call_kwargs(source="system", integration="system_log")
    )
    assert result["entries"][0]["integrations"] == ["system_log"]
    assert not result.get("warnings")


async def test_each_row_of_one_read_gets_its_own_integration(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
) -> None:
    """The dialog is shown again for every row: a row that belongs to no
    integration does not keep the one of the row shown before it."""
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
    assert await cd.async_get_definitions(hass) is not None

    result = await LogTools(component_core_client).get_logs(
        **call_kwargs(source="system")
    )

    # Newest first, as the dialog is shown them.
    assert [(row["message"][0], row["integrations"]) for row in result["entries"]] == [
        ("last of no integration", []),
        ("from group", ["group"]),
        ("from system_log", ["system_log"]),
        ("first of no integration", []),
    ]


async def test_log_reads_do_not_add_up_in_the_dialogs_memory(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
) -> None:
    """The dialog is shown again for every row, on a page that is kept."""
    await set_up_core_logs(hass)
    await hass.services.async_call(
        "system_log",
        "write",
        {"message": "from a library", "logger": "some.library"},
        blocking=True,
    )
    definitions = await cd.async_get_definitions(hass)
    assert definitions is not None
    tools = LogTools(component_core_client)

    def memory() -> int:
        return shared_page(definitions).use(
            PageReader, time.monotonic() + 30, lambda reader: reader.page.memory
        )

    used = []
    for _ in range(15):
        await tools.get_logs(**call_kwargs(source="system"))
        used.append(await hass.async_add_executor_job(memory))

    assert min(used[-4:]) - min(used[1:5]) < 8 * 1024 * 1024
