"""The commands Home Assistant offers, read from Home Assistant.

For ``scripts/native_command_coverage.py``:

- Core's WebSocket commands, from the installed Core: every handler its
  ``websocket_command`` decorator tagged, and what its storage collections
  register on a ``hass`` of their own.
- What the installed frontend calls, from its built JavaScript.
- Supervisor's routes, from its published source, without the catch-all that
  proxies to an app.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import re
import tempfile
import urllib.request
from collections import defaultdict
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple

from native_command_sends import (  # type: ignore[import-not-found]
    ANY,
    HTTP_VERBS,
    SourceReader,
)

COMPONENTS = "homeassistant.components"
COLLECTION_API = "collectionwebsocket"  # Core spells the last part two ways
REGISTERS = re.compile(r"\bwebsocket_command\(|CollectionWeb[sS]ocket\(")
VERSIONS_URL = "https://version.home-assistant.io/stable.json"
SUPERVISOR_API_URL = (
    "https://raw.githubusercontent.com/home-assistant/supervisor/"
    "{version}/supervisor/api/__init__.py"
)
# Supervisor serves the same operations again under /v2, behind a feature flag.
V2_ONLY = "AppVersion.V2]"

JS_COMMAND = re.compile(r'"([a-z0-9_-]+(?:/[a-z0-9_-]+)+)"')
JS_TYPE = re.compile(r'\btype:"([a-z0-9_/-]+)"')
JS_BUILT_TYPE = re.compile(r"\btype:`([^`]*/[^`]*)`")
JS_CALL = re.compile(
    r'\.(?:callWS|sendMessagePromise|subscribeMessage\([^{}"]*,?)\(?\{type:"([^"]+)"'
)
JS_SUPERVISOR = re.compile(
    r'type:"supervisor/api",endpoint:["`]([^"`]+)["`],method:"(\w+)"'
)
# The store's calls go through a helper that takes the endpoint and options.
JS_SUPERVISOR_HELPER = re.compile(r'type:"supervisor/api",endpoint:[\w$]+,method:')
JS_HELPER_CALL = re.compile(r'[\w$]+\([\w$]+,["`](/[^"`]+)["`](?:,\{method:"(\w+)")?')
JS_CORE_PROXY = re.compile(r'callApi\("(\w+)",["`]hassio(/[^"`?]+)["`]')
JS_PART = re.compile(r"\$\{[^{}]*\}")


class CoreCommands(NamedTuple):
    """Each command with the module that registers it, the modules that could
    not be imported, and the storage collections of helper integrations."""

    modules: dict[str, str]
    unread: dict[str, str]
    helper_types: frozenset[str]


@cache
def _registering_files() -> dict[str, Path]:
    """The integration modules that register WebSocket commands."""
    root = Path(importlib.import_module(COMPONENTS).__path__[0])
    return {
        ".".join(
            (COMPONENTS, *path.relative_to(root).with_suffix("").parts)
        ).removesuffix(".__init__"): path
        for path in sorted(root.rglob("*.py"))
        if REGISTERS.search(path.read_text(encoding="utf-8"))
    }


def registering_manifests() -> list[str]:
    """The manifests of the integrations that register commands."""
    root = Path(importlib.import_module(COMPONENTS).__path__[0])
    domains = {
        path.relative_to(root).parts[0] for path in _registering_files().values()
    }
    return [
        (root / domain / "manifest.json").read_text(encoding="utf-8")
        for domain in sorted(domains)
    ]


def _held(node: ast.expr, module: Any) -> Any:
    """What a constant, a name, an attribute or an f-string of them is in the
    imported ``module``."""
    if isinstance(node, ast.Name):
        return getattr(module, node.id)
    if isinstance(node, ast.Attribute):
        return getattr(_held(node.value, module), node.attr)
    if isinstance(node, ast.JoinedStr):
        return "".join(str(_held(part, module)) for part in node.values)
    if isinstance(node, ast.FormattedValue):
        return _held(node.value, module)
    return ast.literal_eval(node)


def _collections(module: Any, path: Path) -> list[Any]:
    """The storage collection APIs ``module`` sets up, built from Core's class
    with the prefix the module gives it."""
    base = importlib.import_module(
        "homeassistant.helpers.collection"
    ).StorageCollectionWebsocket
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call) or len(node.args) < 3:
            continue
        if not ast.unparse(node.func).lower().endswith(COLLECTION_API):
            continue
        kind, prefix, model = (
            _held(part, module) for part in (node.func, node.args[1], node.args[2])
        )
        # Core's own initializer: a subclass's may read the running hass.
        collection = kind.__new__(kind)
        base.__init__(collection, None, prefix, model, {}, {})
        found.append(collection)
    return found


async def _core_commands() -> CoreCommands:
    core = importlib.import_module("homeassistant.core")
    registry_key = importlib.import_module(f"{COMPONENTS}.websocket_api").DOMAIN
    modules: dict[str, str] = {}
    unread: dict[str, str] = {}
    helper_types: set[str] = set()
    for name, path in _registering_files().items():
        try:
            module = importlib.import_module(name)
        except ImportError as err:
            unread[name] = str(err)
            continue
        for value in list(vars(module).values()):
            command = getattr(value, "_ws_command", None)
            if isinstance(command, str):
                modules.setdefault(command, value.__module__)
        for collection in _collections(module, path):
            hass = core.HomeAssistant("")
            collection.async_setup(hass)
            modules.update(dict.fromkeys(hass.data[registry_key], name))
            manifest = path.with_name("manifest.json")
            if manifest.is_file():
                kind = json.loads(manifest.read_text(encoding="utf-8"))
                if kind.get("integration_type") == "helper":
                    helper_types.add(collection.api_prefix)
    return CoreCommands(modules, unread, frozenset(helper_types))


def core_commands() -> CoreCommands:
    return asyncio.run(_core_commands())


class FrontendCalls(NamedTuple):
    commands: set[str]
    requests: set[tuple[str, str]]


def frontend_calls(core: set[str], routes: set[tuple[str, str]]) -> FrontendCalls:
    """What the installed frontend sends. A string that is one of ``core``'s
    commands counts wherever it stands: the build passes many through helpers.
    Any other command counts where it is called."""
    build = Path(importlib.import_module("hass_frontend").where()) / "frontend_latest"
    commands: set[str] = set()
    requests: set[tuple[str, str]] = set()
    for path in build.glob("*.js"):
        text = path.read_text(encoding="utf-8")
        named = {*JS_COMMAND.findall(text), *JS_TYPE.findall(text)}
        commands |= named & core
        commands.update(JS_CALL.findall(text))
        for built in JS_BUILT_TYPE.findall(text):
            pattern = re.compile("[^/]+".join(map(re.escape, JS_PART.split(built))))
            commands |= {command for command in core if pattern.fullmatch(command)}
        found = [(verb, url) for url, verb in JS_SUPERVISOR.findall(text)]
        found += JS_CORE_PROXY.findall(text)
        requests |= {(verb.upper(), JS_PART.sub(ANY, url)) for verb, url in found}
        if JS_SUPERVISOR_HELPER.search(text):
            passed = {
                (verb.upper() or "GET", JS_PART.sub(ANY, url))
                for url, verb in JS_HELPER_CALL.findall(text)
            }
            requests |= {request for request in passed if served_by(request, routes)}
    if not commands:
        raise RuntimeError(f"The frontend's build in {build} gave no commands")
    # A template nested in another cannot be read this way.
    return FrontendCalls(commands, {r for r in requests if "$" not in r[1]})


def _fetch(url: str) -> str:
    # The version endpoint refuses urllib's default User-Agent.
    request = urllib.request.Request(url, headers={"User-Agent": "ha-mcp-ci"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        return str(reply.read().decode("utf-8"))


def stable_supervisor() -> str:
    """The current stable Supervisor's version."""
    return str(json.loads(_fetch(VERSIONS_URL))["supervisor"])


def supervisor_routes(source: str) -> set[tuple[str, str]]:
    """The method and path of each route ``supervisor/api/__init__.py`` adds."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        path = root / "supervisor_api.py"
        path.write_text(source, encoding="utf-8")
        reader = SourceReader(root, [path], {})
    skipped = {
        id(inner)
        for _, node, _ in reader.nodes
        if isinstance(node, ast.If) and ast.unparse(node.test).endswith(V2_ONLY)
        for statement in node.body
        for inner in ast.walk(statement)
    }
    routes: set[tuple[str, str]] = set()
    for _, node, here in reader.nodes:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and ast.unparse(node.func.value) == "web"
            and node.func.attr in HTTP_VERBS
            and id(node) not in skipped
        ):
            for (text,) in reader.strings([node.args[0]], here):
                routes.add((node.func.attr.upper(), re.sub(r"\{[^{}]*\}", ANY, text)))
    if not routes:
        raise RuntimeError("Supervisor's API module gave no routes")
    return routes


def supervisor_source(version: str) -> str:
    return _fetch(SUPERVISOR_API_URL.format(version=version))


def served_by(
    request: tuple[str, str], routes: set[tuple[str, str]]
) -> tuple[str, str] | None:
    """The route that answers ``request``: the one with the fewest open parts."""
    method, path = request
    parts = path.split("/")
    matches: dict[int, list[str]] = defaultdict(list)
    for verb, route in routes:
        names = route.split("/")
        if verb == method and len(names) == len(parts):
            if all(n in (ANY, p) for n, p in zip(names, parts, strict=True)):
                matches[names.count(ANY)].append(route)
    return (method, min(matches[min(matches)])) if matches else None
