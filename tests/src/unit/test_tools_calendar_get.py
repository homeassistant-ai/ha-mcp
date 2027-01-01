"""Reading events with ``ha_config_get_calendar_events``.

The tool reads Core's calendar view (``GET /api/calendars/<entity_id>``), which
keeps the uid and recurrence_id the edit and remove tools need. The view reads
a time without an offset in Home Assistant's time zone, and answers an
unknown calendar entity or a bad time range with a bare 400. The tool runs on
the server's own client against a real ``hass`` whose ``calendar.test`` is
Core's Local Calendar.
"""

import datetime as dt
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.typing import WebSocketGenerator

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.tools import tools_calendar
from ha_mcp.tools.tools_calendar import CalendarTools

from ._calendars import (
    NO_EVENTS,
    calendar_config_dir,
    local_calendar,
    remote_calendar,
    write_event,
)
from ._core_llm_tools import before_2027_1, since_2027_1
from ._error_log_core import expired_token_client
from ._ha_timezone import unresolvable_zone
from ._llm_api_helpers import set_up_core_apis
from ._module_clock import set_module_clock
from ._tool_errors import error_body, error_of

# Core's config directory is this test's ``tmp_path``.
hass_config_dir = calendar_config_dir


async def test_the_default_window_is_the_next_seven_days(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_ws_client: WebSocketGenerator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window runs from now to seven days later: an event an hour away
    and one an hour before the window closes are both in it."""
    # A zone no CI runner uses: a window counted on the server's clock
    # instead of Home Assistant's misses.
    await hass.config.async_set_time_zone("Pacific/Kiritimati")
    now = dt.datetime(2026, 6, 12, 12, tzinfo=dt.UTC)
    set_module_clock(monkeypatch, tools_calendar, now)
    await local_calendar(hass, "Test")
    ws = await hass_ws_client(hass)
    local_now = dt_util.as_local(now).replace(tzinfo=None)
    soon = local_now + dt.timedelta(hours=1)
    late = local_now + dt.timedelta(days=7, hours=-1)
    await write_event(ws, "calendar.test", "Soon", soon)
    await write_event(ws, "calendar.test", "Late", late)

    listed = await CalendarTools(core_client).ha_config_get_calendar_events(
        "calendar.test"
    )

    assert [event["summary"] for event in listed["events"]] == ["Soon", "Late"]


@since_2027_1
async def test_the_answer_says_which_edits_the_calendar_takes(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Core's own tool lists the events, with the uid the edit tools take."""
    await set_up_core_apis(hass)
    await local_calendar(hass, "Test")
    await remote_calendar(hass, "Read only", NO_EVENTS)
    soon = dt_util.now().replace(tzinfo=None) + dt.timedelta(hours=1)
    await write_event(await hass_ws_client(hass), "calendar.test", "Soon", soon)
    read = CalendarTools(component_core_client).ha_config_get_calendar_events

    editable = await read("calendar.test")
    fixed = await read("calendar.read_only")

    assert (editable["can_update_events"], editable["can_delete_events"]) == (
        True,
        True,
    )
    assert (fixed["can_update_events"], fixed["can_delete_events"]) == (False, False)
    [event] = editable["events"]
    assert (event["summary"], bool(event["uid"])) == ("Soon", True)
    assert "warnings" not in editable


@since_2027_1
async def test_a_window_core_cuts_short_says_so_and_a_shorter_one_is_whole(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Core's tool returns only part of a window with many events and says so;
    a shorter window comes back whole, without the mark."""
    await set_up_core_apis(hass)
    await local_calendar(hass, "Test")
    now = dt_util.now()
    first = now.replace(tzinfo=None) + dt.timedelta(hours=1)
    ws = await hass_ws_client(hass)
    await write_event(ws, "calendar.test", "Daily", first, rrule="FREQ=DAILY")
    read = CalendarTools(component_core_client).ha_config_get_calendar_events
    end = (now + dt.timedelta(days=200)).isoformat()

    sooner = (now + dt.timedelta(days=30)).isoformat()

    cut = await read("calendar.test", start=now.isoformat(), end=end, max_results=500)
    whole = await read(
        "calendar.test", start=now.isoformat(), end=sooner, max_results=500
    )

    assert cut["truncated"] is True
    assert len(cut["events"]) < 200
    assert "truncated" not in whole
    assert whole["events"]
    assert whole["events"] == cut["events"][: len(whole["events"])]


@since_2027_1
async def test_a_calendar_core_does_not_have_is_refused_in_cores_words(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_core_apis(hass)
    await local_calendar(hass, "Test")

    with pytest.raises(ToolError) as exc:
        await CalendarTools(component_core_client).ha_config_get_calendar_events(
            "calendar.nowhere"
        )

    assert "calendar.nowhere" in error_of(exc)["message"]


@before_2027_1
async def test_an_older_core_reads_the_events_and_names_the_version_the_flags_need(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Delete once 2027.1 is released."""
    await set_up_core_apis(hass)
    await local_calendar(hass, "Test")

    listed = await CalendarTools(component_core_client).ha_config_get_calendar_events(
        "calendar.test"
    )

    assert listed["events"] == []
    assert "2027.1" in listed["warnings"][0]


async def test_without_the_component_the_events_come_with_a_warning(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await local_calendar(hass, "Test")

    listed = await CalendarTools(core_client).ha_config_get_calendar_events(
        "calendar.test"
    )

    assert listed["events"] == []
    assert listed["warnings"][0].startswith("can_update_events, can_delete_events")


@pytest.mark.parametrize("given", ["start", "end"])
async def test_a_bound_without_an_offset_pairs_with_a_default_on_home_assistants_clock(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_ws_client: WebSocketGenerator,
    monkeypatch: pytest.MonkeyPatch,
    given: str,
) -> None:
    """A bound without an offset, as the tool's example gives it, must not
    fail against the default of the other: Core cannot compare it with a
    time that has an offset. Core reads both on Home Assistant's clock, so
    the default must sit there too, not on this server's or UTC's. The
    given bound itself is kept."""
    now = dt.datetime(2026, 6, 12, 12, tzinfo=dt.UTC)
    set_module_clock(monkeypatch, tools_calendar, now)
    await local_calendar(hass, "Test")
    ws = await hass_ws_client(hass)
    local_now = dt_util.as_local(now).replace(tzinfo=None)
    for summary, delta in [
        ("Past", dt.timedelta(hours=-1)),
        ("Now", dt.timedelta()),
        ("Soon", dt.timedelta(hours=1)),
        ("Later", dt.timedelta(hours=3)),
        ("Beyond", dt.timedelta(days=7, hours=1)),
    ]:
        await write_event(ws, "calendar.test", summary, local_now + delta)
    bound, expected = {
        "start": (local_now + dt.timedelta(minutes=30), ["Soon", "Later"]),
        "end": (local_now + dt.timedelta(hours=2), ["Now", "Soon"]),
    }[given]

    listed = await CalendarTools(core_client).ha_config_get_calendar_events(
        "calendar.test", **{given: bound.isoformat()}
    )

    assert [event["summary"] for event in listed["events"]] == expected


async def test_a_start_python_cannot_read_pairs_like_one_without_an_offset(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_ws_client: WebSocketGenerator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core also reads a single-digit month, which Python's parser refuses;
    without an offset, the default end beside it must have none either."""
    now = dt.datetime(2026, 6, 12, 12, tzinfo=dt.UTC)
    set_module_clock(monkeypatch, tools_calendar, now)
    await local_calendar(hass, "Test")
    ws = await hass_ws_client(hass)
    local_now = dt_util.as_local(now).replace(tzinfo=None)
    await write_event(ws, "calendar.test", "Soon", local_now + dt.timedelta(hours=1))
    start = f"{local_now:%Y}-{local_now.month}-{local_now:%dT%H:%M:%S}"

    listed = await CalendarTools(core_client).ha_config_get_calendar_events(
        "calendar.test", start=start
    )

    assert [event["summary"] for event in listed["events"]] == ["Soon"]


@pytest.mark.parametrize("given", ["start", "end"])
async def test_a_bound_with_an_offset_pairs_with_the_default_of_the_other(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_ws_client: WebSocketGenerator,
    monkeypatch: pytest.MonkeyPatch,
    given: str,
) -> None:
    """Core cannot compare a time with an offset against one without, so
    beside an ISO 8601 bound with an offset the omitted bound must carry
    one too."""
    now = dt.datetime(2026, 6, 12, 12, tzinfo=dt.UTC)
    set_module_clock(monkeypatch, tools_calendar, now)
    await local_calendar(hass, "Test")
    ws = await hass_ws_client(hass)
    local_now = dt_util.as_local(now).replace(tzinfo=None)
    await write_event(ws, "calendar.test", "Soon", local_now + dt.timedelta(hours=1))
    bound = {
        "start": now - dt.timedelta(hours=1),
        "end": now + dt.timedelta(days=1),
    }[given]

    listed = await CalendarTools(core_client).ha_config_get_calendar_events(
        "calendar.test", **{given: bound.isoformat()}
    )

    assert [event["summary"] for event in listed["events"]] == ["Soon"]


@pytest.mark.parametrize(
    ("bounds", "failure", "code"),
    [
        ({}, "unreachable", "CONNECTION_FAILED"),
        ({"start": "2026-06-12T08:00:00"}, "unreachable", "CONNECTION_FAILED"),
        ({"start": "2026-06-12T08:00:00+00:00"}, "unreachable", "CONNECTION_FAILED"),
        ({}, "unresolvable", "VALIDATION_INVALID_PARAMETER"),
    ],
    ids=["none", "start_without_offset", "start_with_offset", "zone_unresolvable"],
)
async def test_a_default_bound_needs_the_time_zone(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    bounds: dict[str, str],
    failure: str,
    code: str,
) -> None:
    """A default end counts seven days on Home Assistant's calendar, and a
    default beside a bound without an offset sits on its clock; without its
    time zone, unreachable or unknown to this server, they would be counted
    in UTC, so the read is refused."""
    set_module_clock(
        monkeypatch, tools_calendar, dt.datetime(2026, 6, 12, 12, tzinfo=dt.UTC)
    )
    await local_calendar(hass, "Test")
    if failure == "unreachable":
        monkeypatch.setattr(
            core_client,
            "get_config",
            AsyncMock(side_effect=HomeAssistantConnectionError("network down")),
        )
    else:
        await unresolvable_zone(hass, monkeypatch)

    with pytest.raises(ToolError) as exc_info:
        await CalendarTools(core_client).ha_config_get_calendar_events(
            "calendar.test", **bounds
        )

    error = error_of(exc_info)
    assert error["code"] == code
    assert "Home Assistant's time zone" in error["message"]


# Core leaves the heartbeat timer of the socket it refused.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_rejected_token_is_not_reported_as_a_lost_connection(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The zone is read first; when Core refuses the token there, the refusal
    carries that code instead of pointing at the connection."""
    await local_calendar(hass, "Test")

    async with expired_token_client(core_client) as stale:
        with pytest.raises(ToolError) as exc_info:
            await CalendarTools(stale).ha_config_get_calendar_events("calendar.test")

    error = error_of(exc_info)
    assert error["code"] == "AUTH_INVALID_TOKEN"
    assert "Home Assistant's time zone" in error["message"]


async def test_a_read_with_both_bounds_needs_no_time_zone(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the refusal advises: with both bounds given the zone is not read."""
    await local_calendar(hass, "Test")
    monkeypatch.setattr(
        core_client,
        "get_config",
        AsyncMock(side_effect=HomeAssistantConnectionError("network down")),
    )

    listed = await CalendarTools(core_client).ha_config_get_calendar_events(
        "calendar.test", start="2026-06-12T08:00:00", end="2026-06-13T08:00:00"
    )

    assert listed["events"] == []


@pytest.mark.parametrize(
    "start_given", [False, True], ids=["no_bound", "start_with_offset"]
)
async def test_the_default_end_is_seven_days_on_home_assistants_calendar(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hass_ws_client: WebSocketGenerator,
    monkeypatch: pytest.MonkeyPatch,
    start_given: bool,
) -> None:
    """Across a DST change seven days on Home Assistant's calendar are an
    hour more or less than 168 hours; the default end must keep the local
    hour, so an event just before it stays in the window and one just after
    it stays out."""
    now = dt.datetime(2026, 10, 30, 12, tzinfo=dt.UTC)
    set_module_clock(monkeypatch, tools_calendar, now)
    local_now = dt_util.as_local(now)
    local_end = (local_now.replace(tzinfo=None) + dt.timedelta(days=7)).replace(
        tzinfo=local_now.tzinfo
    )
    hours = local_end.astimezone(dt.UTC) - local_now.astimezone(dt.UTC)
    assert hours > dt.timedelta(days=7), "no fall-back DST change"
    await local_calendar(hass, "Test")
    ws = await hass_ws_client(hass)
    wall_end = local_end.replace(tzinfo=None)
    for summary, minutes in [("Edge", -30), ("Late", 30)]:
        await write_event(
            ws, "calendar.test", summary, wall_end + dt.timedelta(minutes=minutes)
        )
    bounds = {"start": (now - dt.timedelta(hours=1)).isoformat()} if start_given else {}

    listed = await CalendarTools(core_client).ha_config_get_calendar_events(
        "calendar.test", **bounds
    )

    assert [event["summary"] for event in listed["events"]] == ["Edge"]


async def test_the_default_start_is_now_also_in_a_repeated_hour(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the second pass of the hour a fall-back DST change repeats, a time
    without an offset names the first pass; Core's view must still hand the
    calendar now as the start.

    Local Calendar compares the events it creates by wall time in Home
    Assistant's zone, where both passes look alike, so the start is read where
    the view hands it on.
    """
    now = dt.datetime(2026, 11, 1, 9, 30, tzinfo=dt.UTC)
    set_module_clock(monkeypatch, tools_calendar, now)
    first_pass = dt_util.as_local(now - dt.timedelta(hours=1))
    assert first_pass.replace(tzinfo=None) == dt_util.as_local(now).replace(
        tzinfo=None
    ), "no repeated hour"
    entity = await local_calendar(hass, "Test")

    with patch.object(
        entity, "async_get_events", wraps=entity.async_get_events
    ) as reads:
        await CalendarTools(core_client).ha_config_get_calendar_events("calendar.test")

    assert [dt_util.as_utc(call.args[1]) for call in reads.await_args_list] == [now]


async def test_a_read_core_refuses_names_what_its_bare_400_can_mean(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's 400 carries no reason; the leading hint lists the ones it has."""
    await local_calendar(hass, "Test")

    with pytest.raises(ToolError) as exc_info:
        await CalendarTools(core_client).ha_config_get_calendar_events(
            "calendar.missing"
        )

    hint = error_of(exc_info)["suggestions"][0]
    assert "'calendar.missing' is not a calendar entity" in hint


async def test_a_calendar_id_that_climbs_its_path_reads_no_other_endpoint(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The id is one path segment: one climbing to Core's states, which answers
    200, is refused as no calendar."""
    await local_calendar(hass, "Test")

    with pytest.raises(ToolError):
        await CalendarTools(core_client).ha_config_get_calendar_events(
            "calendar.x/../../states?"
        )


async def test_a_refused_read_shows_the_bounds_it_sent(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller gave only an end in the past: the start Core refused as
    later than it is the default, which the error has to show."""
    set_module_clock(
        monkeypatch, tools_calendar, dt.datetime(2026, 6, 12, 12, tzinfo=dt.UTC)
    )
    await local_calendar(hass, "Test")

    with pytest.raises(ToolError) as exc_info:
        await CalendarTools(core_client).ha_config_get_calendar_events(
            "calendar.test", end="2020-01-01T00:00:00"
        )

    body = error_body(exc_info)
    assert body["end"] == "2020-01-01T00:00:00"
    assert body["start"].startswith("2026-06-12T")
    assert "bounds sent" in body["error"]["suggestions"][0]


async def test_a_read_core_cannot_compare_gets_the_hint_for_its_500(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core answers a bare 500 for one bound with an offset and one without;
    the calendar exists, so the hint is about the bounds, not the search."""
    await local_calendar(hass, "Test")

    with pytest.raises(ToolError) as exc_info:
        await CalendarTools(core_client).ha_config_get_calendar_events(
            "calendar.test",
            start="2026-06-12T08:00:00+00:00",
            end="2026-06-13T08:00:00",
        )

    [hint] = error_of(exc_info)["suggestions"]
    assert "UTC offset" in hint
