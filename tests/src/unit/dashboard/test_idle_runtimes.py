"""QuickJS pages and sandboxes give their memory back (#3575).

Each is kept for the next call. One no call has used for a while, or whose
config entry unloads, is closed and made again at the next use.
"""

from __future__ import annotations

import importlib
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.ha_mcp_tools import runtime_holders
from custom_components.ha_mcp_tools.page_host import PageReader
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings
from ha_mcp.tools.tools_config_dashboards import DashboardConfigTools

from .._card_definitions_core import (
    CardIndex,
    InstallCustomCard,
    cc,
    cd,
)
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import custom_cards as custom_cards
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import installed_custom_card as installed_custom_card
from .._config_flow_core import add_tools_entry
from .._server_entry import add_server_entry, replace_server, set_up

Threads = Callable[[], int]
Later = Callable[[float], Awaitable[None]]


@pytest.fixture
async def quickjs_threads(hass: HomeAssistant) -> Threads:
    """How many QuickJS threads run that this test's calls started."""
    # quickjs-ng 0.17 starts one on import that no page or card owns.
    await hass.async_add_executor_job(importlib.import_module, "quickjs")
    before = set(threading.enumerate())

    def count() -> int:
        started = set(threading.enumerate()) - before
        return sum(thread.name.startswith("quickjs-") for thread in started)

    return count


@pytest.fixture
def later(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Later:
    """Let that many seconds pass for the kept runtimes, up to the idle check."""
    passed = 0.0
    monkeypatch.setattr(runtime_holders, "clock", lambda: time.monotonic() + passed)

    async def wait(seconds: float) -> None:
        nonlocal passed
        passed += seconds
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1))
        await hass.async_block_till_done(wait_background_tasks=True)

    return wait


async def _save_a_dashboard(hass: HomeAssistant) -> str:
    """Keeps the dashboard page and the card's own sandbox."""
    return "\n".join(
        await cd.async_card_warnings(
            hass, {"views": [{"cards": [{"type": "custom:kept-card"}]}]}
        )
    )


async def _describe_a_card(hass: HomeAssistant) -> str:
    """Keeps a page of the frontend."""
    definitions = await cd.async_get_definitions(hass)
    assert definitions is not None
    return str(await hass.async_add_executor_job(definitions.describe, "tile"))


@pytest.mark.parametrize(
    ("use", "says"),
    [(_save_a_dashboard, "a verdict"), (_describe_a_card, "tile")],
)
async def test_runtimes_nothing_uses_are_closed_and_made_again(
    hass: HomeAssistant,
    card_index: CardIndex,
    installed_custom_card: InstallCustomCard,
    quickjs_threads: Threads,
    later: Later,
    use: Callable[[HomeAssistant], Awaitable[str]],
    says: str,
) -> None:
    """They held hundreds of megabytes until Home Assistant restarted. One in
    regular use stays: making it again takes seconds."""
    await installed_custom_card("kept-card", "throw new Error('a verdict');")
    answer = await use(hass)
    assert says in answer
    kept = quickjs_threads()
    assert kept

    for _ in range(2):
        await later(runtime_holders.HOLD_SECONDS * 0.9)
        assert quickjs_threads() == kept
        assert await use(hass) == answer

    await later(runtime_holders.HOLD_SECONDS)
    assert quickjs_threads() == 0

    assert await use(hass) == answer
    assert quickjs_threads() == kept


@pytest.mark.parametrize("minutes", [1, 20])
async def test_a_save_can_ask_for_a_shorter_or_longer_hold(
    installed_custom_card: InstallCustomCard,
    card_index: CardIndex,
    component_core_client: HomeAssistantClient,
    quickjs_threads: Threads,
    later: Later,
    minutes: int,
) -> None:
    """An agent that waits for its user would find the card checker closed, and
    the next save would take seconds longer."""
    await installed_custom_card("kept-card")
    await DashboardConfigTools(component_core_client).ha_config_set_dashboard(
        url_path="held-dashboard",
        title="Held",
        config={"views": [{"cards": [{"type": "custom:kept-card"}]}]},
        card_check_hold_minutes=minutes,
        MandatoryBPS=False,
    )

    await later((minutes - 0.5) * 60)
    assert quickjs_threads()

    await later(60)
    assert quickjs_threads() == 0


@pytest.mark.parametrize(
    ("checks", "hold", "says"),
    [(True, 0, "a verdict"), (False, None, "turned off")],
)
async def test_a_save_can_leave_no_memory_behind(
    installed_custom_card: InstallCustomCard,
    card_index: CardIndex,
    component_core_client: HomeAssistantClient,
    quickjs_threads: Threads,
    monkeypatch: pytest.MonkeyPatch,
    checks: bool,
    hold: int | None,
    says: str,
) -> None:
    """A machine with little memory would run short of it after every save, or
    already during the check."""
    monkeypatch.setattr(get_global_settings(), "dashboard_card_check", checks)
    await installed_custom_card("kept-card", "throw new Error('a verdict');")
    result = await DashboardConfigTools(component_core_client).ha_config_set_dashboard(
        url_path="freed-dashboard",
        title="Freed",
        config={"views": [{"cards": [{"type": "custom:kept-card"}]}]},
        card_check_hold_minutes=hold,
        MandatoryBPS=False,
    )

    assert says in "\n".join(result["warnings"])
    assert quickjs_threads() == 0


async def test_a_longer_hold_survives_a_check_that_timed_out_and_a_later_save(
    hass: HomeAssistant,
    installed_custom_card: InstallCustomCard,
    card_index: CardIndex,
    quickjs_threads: Threads,
    later: Later,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow check is what the longer hold is asked for: it finishes after the
    save was answered, and its page is the one to keep."""
    spin = (
        "if (arguments[0].slow)"
        " { const from = Date.now(); while (Date.now() - from < 1500) {} }"
    )
    await installed_custom_card("kept-card", spin)
    await _save_a_dashboard(hass)
    slow = {"views": [{"cards": [{"type": "custom:kept-card", "slow": True}]}]}
    with monkeypatch.context() as patch:
        patch.setattr(cd, "CARD_WORK_SECONDS", 1)
        [notice] = await cd.async_card_warnings(hass, slow, hold_minutes=20)
    assert "took longer than" in notice
    await hass.async_block_till_done(wait_background_tasks=True)

    await _save_a_dashboard(hass)

    await later(15 * 60)
    assert quickjs_threads()


def test_a_card_file_that_did_not_load_is_not_run_again_after_an_idle_close(
    custom_cards: cc.CustomCards, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Every broken file of a large install would take its share of the time the
    next save has for its checks."""
    broken = tmp_path / "broken.js"
    broken.write_text("throw new Error('broken');", encoding="utf-8")
    caplog.set_level(logging.DEBUG, cc.__name__)

    custom_cards.refresh([broken])
    custom_cards.release()
    custom_cards.refresh([broken])

    assert caplog.text.count("broken.js did not load") == 1
    [resource] = custom_cards.status()["resources"]
    assert resource["resource"] == str(broken)


async def _tools_entry(hass: HomeAssistant) -> MockConfigEntry:
    return await add_tools_entry(hass, loaded=True)


async def _server_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = add_server_entry(hass)
    assert await set_up(hass, entry)
    return entry


@pytest.mark.parametrize("set_up_entry", [_tools_entry, _server_entry])
async def test_unloading_an_entry_closes_the_runtimes(
    hass: HomeAssistant,
    card_index: CardIndex,
    installed_custom_card: InstallCustomCard,
    quickjs_threads: Threads,
    monkeypatch: pytest.MonkeyPatch,
    set_up_entry: Callable[[HomeAssistant], Awaitable[MockConfigEntry]],
) -> None:
    """A reload left every thread and its memory behind."""
    replace_server(monkeypatch)
    await installed_custom_card("kept-card")
    entry = await set_up_entry(hass)
    await _save_a_dashboard(hass)
    await _describe_a_card(hass)
    assert quickjs_threads()

    assert await hass.config_entries.async_unload(entry.entry_id)

    assert quickjs_threads() == 0


async def test_an_unload_leaves_a_page_in_use_to_the_idle_check(
    hass: HomeAssistant, card_index: CardIndex, quickjs_threads: Threads, later: Later
) -> None:
    """The unload would otherwise wait for the call, or end its page; a page it
    left for good would keep its memory until a restart."""
    entry = await add_tools_entry(hass, loaded=True)
    definitions = await cd.async_get_definitions(hass)
    assert definitions is not None
    started, go_on = threading.Event(), threading.Event()

    def busy(reader: PageReader) -> object:
        started.set()
        assert go_on.wait(10)
        return reader.page.call("__refusals")

    call = hass.async_add_executor_job(definitions.editors, busy)
    assert await hass.async_add_executor_job(started.wait, 10)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert quickjs_threads()

    go_on.set()
    assert await call == []
    await later(runtime_holders.HOLD_SECONDS)
    assert quickjs_threads() == 0
