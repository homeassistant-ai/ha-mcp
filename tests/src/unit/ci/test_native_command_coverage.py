"""The native-command coverage report misses no command and claims none.

``scripts/native_command_coverage.py`` compares what Home Assistant offers with
what the tools send (#2632). A command it does not find, or counts as sent when
no tool sends it, is a gap nobody sees.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"
sys.path.insert(0, str(SCRIPTS))
coverage = importlib.import_module("native_command_coverage")
sends = importlib.import_module("native_command_sends")
sources = importlib.import_module("native_command_sources")

# The scan of Core runs a loop of its own in an executor thread.
pytestmark = pytest.mark.loop_debug


def _sent(tmp_path: Path, code: str, **runtime: frozenset[str]):
    tools = tmp_path / "ha_mcp" / "tools"
    tools.mkdir(parents=True)
    (tools / "tools_x.py").write_text(code, encoding="utf-8")
    return sends.Sent(tmp_path, runtime)


async def test_every_command_core_registers_is_found(hass: HomeAssistant) -> None:
    """What a running Core holds in its registry, the scan reads without one;
    and every command the installed frontend calls is one of them, or belongs
    to an integration whose library the test environment lacks."""
    for domain in ("config", "lovelace", "person", "tag", "timer", "automation"):
        assert await async_setup_component(hass, domain, {})
    core = await hass.async_add_executor_job(sources.core_commands)
    assert set(hass.data["websocket_api"]) <= set(core.modules)

    calls = await hass.async_add_executor_job(
        sources.frontend_calls, set(core.modules), set()
    )
    unread = {module.split(".")[2] for module in core.unread}
    assert len(calls.commands) > len(core.modules) / 2
    assert {c.split("/")[0] for c in calls.commands - set(core.modules)} <= unread


BUILT = """
from typing import Literal

_LIST = "zone/list"
_PATHS = {"start": ("/addons/{slug}/start", 60), "stop": ("/addons/{slug}/stop", 9)}

async def rows(client, kind):
    return await client.send_websocket_message({"type": f"config/{kind}_registry/list"})

async def both(client):
    await rows(client, "area")
    for kind in ("floor", "label"):
        await rows(client, kind)

async def by_literal(client, action: Literal["create", "delete"]):
    message = {}
    message["type"] = f"calendar/event/{action}"
    await client.send_websocket_message(message)

async def by_constant(ws):
    await ws.send_command(_LIST)

async def by_runtime(client, helper_type: str):
    await client.send_websocket_message({"type": helper_type + "/update"})

async def by_table(client, action, slug):
    path, timeout = _PATHS[action]
    await supervisor(client, path.format(slug=slug), "POST")

async def by_default(client, slug):
    await supervisor(client, f"/addons/{slug}/info")

async def supervisor(client, endpoint, method="GET"):
    await client.send_websocket_message(
        {"type": "supervisor/api", "endpoint": endpoint, "method": method.lower()}
    )
"""


def test_commands_built_from_parts_count_as_sent(tmp_path: Path) -> None:
    """A command put together from constants, callers' arguments, a Literal, a
    lookup table or a value read at run time is no gap, and each Supervisor
    path keeps the method it is sent with."""
    sent = _sent(tmp_path, BUILT, helper_type=frozenset({"counter", "timer"}))
    assert sent.commands == {
        "config/area_registry/list",
        "config/floor_registry/list",
        "config/label_registry/list",
        "calendar/event/create",
        "calendar/event/delete",
        "zone/list",
        "counter/update",
        "timer/update",
        "supervisor/api",
    }
    assert sent.requests == {
        ("GET", "/addons/{}/info"),
        ("POST", "/addons/{}/start"),
        ("POST", "/addons/{}/stop"),
    }
    assert not sent.unnamed


NOT_SENT = '''
READS = frozenset({"trace/get"})
USE_INSTEAD = {"zone/create": "ha_set_zone"}

async def escape_hatch(client, ws_command: str, params: dict):
    """Sends zone/delete, for example."""
    if ws_command == "config/auth/create" or ws_command in READS:
        return USE_INSTEAD.get("zone/create")
    return await client.send_websocket_message({"type": ws_command, **params})
'''


def test_a_command_only_the_caller_names_is_not_coverage(tmp_path: Path) -> None:
    """An escape hatch reaches everything, and a command the source only
    mentions (a permission list, a refusal, a docstring) is not sent."""
    sent = _sent(tmp_path, NOT_SENT)
    assert not sent.commands
    assert set(sent.unnamed) == {sends.ANY}


SUPERVISOR_SOURCE = """
class RestAPI:
    def _logs(self, path, app):
        app.add_routes([web.get(f"{path}/logs/boots/{{bootid}}", self.logs)])

    def _apps(self, app):
        self._logs("/core", app)
        if app is self.versions[AppVersion.V1]:
            app.add_routes([web.post("/addons/{app}/start", api.start)])
        if app is self.versions[AppVersion.V2]:
            app.add_routes([web.post("/apps/{app}/start", api.start)])
"""


def test_supervisor_routes_are_read_through_its_helpers() -> None:
    """A route whose path a helper completes is found under each path, and one
    behind the v2 feature flag is left out."""
    assert sources.supervisor_routes(SUPERVISOR_SOURCE) == {
        ("GET", "/core/logs/boots/{}"),
        ("POST", "/addons/{}/start"),
    }


@pytest.mark.parametrize(
    ("request_", "route"),
    [
        (("GET", "/jobs/info"), ("GET", "/jobs/info")),
        (("GET", "/jobs/{}"), ("GET", "/jobs/{}")),
        (("POST", "/jobs/info"), None),
    ],
)
def test_a_request_covers_only_the_route_that_answers_it(
    request_: tuple[str, str], route: tuple[str, str] | None
) -> None:
    routes = {("GET", "/jobs/info"), ("GET", "/jobs/{}")}
    assert sources.served_by(request_, routes) == route


def _section(report: str, title: str) -> str:
    return next(s for s in report.split("\n## ") if s.startswith(title))


def test_the_report_names_new_commands_and_spent_entries() -> None:
    """A command on neither list is what the report is for; an entry whose
    command a tool sends by now, or Home Assistant dropped, has to go."""
    native = {
        name: coverage.Native(coverage.CORE, "module", True)
        for name in ("a/new", "a/sent", "a/open", "a/omitted")
    }
    report = coverage.Report(
        versions={},
        native=native,
        sent={"a/sent"},
        listed=coverage.Listed(
            omitted={"a/omitted": "why", "a/gone": "why"},
            open={"a/open": "page", "a/sent": "page"},
        ),
        unknown=set(),
        unread={},
        unnamed={},
    ).markdown()
    assert "| 4 | 1 | 1 | 1 | 1 |" in report
    assert "`a/new`" in _section(report, "New")
    assert "`a/open`" in _section(report, "Open gaps")
    spent = _section(report, "To remove")
    assert "`a/sent`" in spent and "`a/gone`" in spent
    assert "`a/omitted`" not in spent


def test_an_unread_module_makes_no_command_look_dropped() -> None:
    """A command may be registered by a module that could not be imported, so
    its entry stays; a Supervisor route no longer served still has to go."""
    report = coverage.Report(
        versions={},
        native={},
        sent=set(),
        listed=coverage.Listed(
            omitted={"a/unread": "why", "GET /gone": "why"}, open={}
        ),
        unknown={"b/unread"},
        unread={"homeassistant.components.a": "No module named 'a_library'"},
        unnamed={},
    ).markdown()
    spent = _section(report, "To remove")
    assert "`GET /gone`" in spent and "`a/unread`" not in spent
    assert "could not be imported" in _section(report, "Called by the frontend")


def test_a_frontend_without_its_build_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job fails instead of reporting that the frontend calls nothing."""
    monkeypatch.setattr("hass_frontend.where", lambda: tmp_path)
    with pytest.raises(RuntimeError):
        sources.frontend_calls({"a/list"}, set())


def test_the_gaps_file_gives_every_command_one_reason() -> None:
    path = SCRIPTS.parent / coverage.GAPS_NAME
    listed = coverage.load_gaps(path.read_text(encoding="utf-8"))
    assert listed.omitted and listed.open


@pytest.mark.parametrize(
    "text",
    [
        "{omitted: [{reason: '', commands: [a/b]}], open: []}",
        "{omitted: [{reason: x, commands: [a/b]}], open: [{purpose: y, commands: [a/b]}]}",
    ],
    ids=["no reason", "listed twice"],
)
def test_a_gap_without_one_reason_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        coverage.load_gaps(text)
