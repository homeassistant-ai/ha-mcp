"""Report the native Home Assistant commands no dedicated tool sends (#2632).

Compares what Home Assistant offers (``native_command_sources.py``: Core's
WebSocket commands, the installed frontend's calls, Supervisor's routes) with
what the tools send (``native_command_sends.py``) and prints a Markdown report.
Core's REST API and actions are not compared.
``.github/workflows/native-command-coverage.yml`` runs it weekly against the
current stable Core, frontend and Supervisor. A gap never fails it; only a
source it cannot read does.

``tests/src/unit/native_command_gaps.yml`` lists the commands no tool sends:
those left out on purpose, each group with a one-line reason, and the open
gaps. The open list only shrinks. The report names each command on neither
list, and each entry to remove because a tool sends it now or Home Assistant
no longer has it.

``--requirements`` prints the libraries the integrations with WebSocket
commands need, so that the job can import them.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

import yaml  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parent))

import native_command_sources as sources  # type: ignore[import-not-found]
from native_command_sends import Sent  # type: ignore[import-not-found]
from sync_dev_integration_pins import (  # type: ignore[import-not-found]
    manifest_requirements,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GAPS_NAME = "tests/src/unit/native_command_gaps.yml"
CORE = "Core WebSocket command"
SUPERVISOR = "Supervisor route"


class Native(NamedTuple):
    """One command Home Assistant offers."""

    source: str
    detail: str  # the Core module that registers it
    in_frontend: bool


class Listed(NamedTuple):
    """The gaps file: each command with its group's reason or purpose."""

    omitted: dict[str, str]
    open: dict[str, str]


def load_gaps(text: str) -> Listed:
    data = yaml.safe_load(text)
    if set(data) != {"omitted", "open"}:
        raise ValueError(f"{GAPS_NAME}: holds exactly `omitted` and `open`")
    lists: dict[str, dict[str, str]] = {"omitted": {}, "open": {}}
    for name, key in (("omitted", "reason"), ("open", "purpose")):
        for group in data[name] or []:
            why = group[key].strip()
            if set(group) != {key, "commands"} or not why or "\n" in why:
                raise ValueError(f"{GAPS_NAME}: a {name} group needs a one-line {key}")
            for command in group["commands"]:
                if any(command in listed for listed in lists.values()):
                    raise ValueError(f"{GAPS_NAME}: {command} is listed twice")
                lists[name][command] = why
    return Listed(**lists)


class Report(NamedTuple):
    versions: dict[str, str]
    native: dict[str, Native]
    sent: set[str]
    listed: Listed
    unknown: set[str]  # frontend calls that match nothing Core or Supervisor has
    unread: dict[str, str]
    unnamed: dict[str, set[str]]

    def _count(self, commands: Iterable[str]) -> str:
        native = set(commands)
        gaps = native - self.sent
        parts = (
            native,
            native & self.sent,
            gaps & set(self.listed.omitted),
            gaps & set(self.listed.open),
            gaps - set(self.listed.omitted) - set(self.listed.open),
        )
        return " | ".join(str(len(part)) for part in parts)

    def markdown(self) -> str:
        versions = ", ".join(f"{name} {v}" for name, v in self.versions.items())
        lines = [
            "# Native command coverage",
            "",
            versions,
            "",
            "The dedicated tools count, not `ha_call_service` with `ws_command`,",
            "the app proxy, Code Mode or the integration command bridge.",
            "",
            "| Source | Commands | Sent by a tool | Left out on purpose | Open gap | New |",
            "|---|---|---|---|---|---|",
        ]
        for source in (CORE, SUPERVISOR):
            rows = {c: n for c, n in self.native.items() if n.source == source}
            used = [command for command, native in rows.items() if native.in_frontend]
            lines.append(f"| {source}s | {self._count(rows)} |")
            lines.append(f"| of which the frontend calls | {self._count(used)} |")
        listed = {**self.listed.omitted, **self.listed.open}
        new = set(self.native) - self.sent - set(listed)
        lines += self._table(
            f"New: neither sent nor in `{GAPS_NAME}`", dict.fromkeys(new, "")
        )
        open_gaps = {
            command: purpose
            for command, purpose in self.listed.open.items()
            if command in self.native and command not in self.sent
        }
        lines += self._table("Open gaps", open_gaps)
        stale = {
            command: "a tool sends it"
            if command in self.sent
            else "not offered any more"
            for command in listed
            if command in self.sent
            or (command not in self.native and not self._may_be_unread(command))
        }
        lines += self._table(f"To remove from `{GAPS_NAME}`", stale)
        lines += self._table(
            "Called by the frontend, found in neither Core nor Supervisor",
            {
                command: "perhaps in a module that could not be imported"
                if self._may_be_unread(command)
                else ""
                for command in self.unknown
            },
        )
        lines += self._table("Core modules that could not be imported", self.unread)
        lines += self._table(
            "Sends whose command the source does not name (not counted)",
            {text: ", ".join(sorted(where)) for text, where in self.unnamed.items()},
        )
        return "\n".join(lines) + "\n"

    def _may_be_unread(self, command: str) -> bool:
        """Whether a Core module that could not be imported may register
        ``command``; a Supervisor route starts with its method."""
        return bool(self.unread) and " " not in command

    def _table(self, title: str, rows: dict[str, str]) -> list[str]:
        lines = ["", f"## {title} ({len(rows)})", ""]
        if not rows:
            return [*lines, "None."]
        lines += ["| Command | Registered in | Frontend | |", "|---|---|---|---|"]
        for command, note in sorted(rows.items()):
            native = self.native.get(command, Native("", "", False))
            used = "yes" if native.in_frontend else ""
            lines.append(f"| `{command}` | {native.detail} | {used} | {note} |")
        return lines


def build_report(repo: Path = REPO_ROOT) -> Report:
    supervisor = sources.stable_supervisor()
    routes = sources.supervisor_routes(sources.supervisor_source(supervisor))
    core = sources.core_commands()
    frontend = sources.frontend_calls(set(core.modules), routes)
    helpers = importlib.import_module("ha_mcp.storage_helper_types")
    # The helper tools take every collection of a helper integration, read from
    # Core at run time, and the ones their fallback names.
    kinds = core.helper_types | helpers.SIMPLE_HELPER_TYPES
    sent = Sent(repo / "src", {"helper_type": kinds})
    called = {
        request: sources.served_by(request, routes) for request in frontend.requests
    }
    native = {
        command: Native(CORE, module, command in frontend.commands)
        for command, module in core.modules.items()
    } | {
        " ".join(route): Native(SUPERVISOR, "", route in called.values())
        for route in routes
    }
    served = {sources.served_by(request, routes) for request in sent.requests}
    return Report(
        versions={
            "Core": importlib.metadata.version("homeassistant"),
            "frontend": importlib.metadata.version("home-assistant-frontend"),
            "Supervisor": supervisor,
        },
        native=native,
        sent=(sent.commands & set(core.modules))
        | {" ".join(route) for route in served if route},
        listed=load_gaps((repo / GAPS_NAME).read_text(encoding="utf-8")),
        unknown=(frontend.commands - set(core.modules))
        | {" ".join(request) for request, route in called.items() if route is None},
        unread=core.unread,
        unnamed=sent.unnamed,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--requirements",
        action="store_true",
        help="print the requirements of the integrations with WebSocket commands",
    )
    if parser.parse_args(argv).requirements:
        manifests = sources.registering_manifests()
        print("\n".join(manifest_requirements(manifests).values()))
        return 0
    print(build_report().markdown(), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
