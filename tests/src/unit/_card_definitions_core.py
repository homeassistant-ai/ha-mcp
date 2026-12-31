"""Home Assistant's real frontend, the card index built from it, and custom cards.

The card index reads the frontend Core serves: the ``home-assistant-frontend``
package (the dev group pins it), which ``hass_frontend.where()`` names. These
helpers give a test that real build and the real custom-card sandbox; nothing of
the frontend is written by a test.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import hass_frontend
import homeassistant
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.ha_mcp_tools import card_definitions as cd
from custom_components.ha_mcp_tools import custom_cards as cc
from custom_components.ha_mcp_tools import dashboard_cards_ws as dcw
from custom_components.ha_mcp_tools import page_scripts
from ha_mcp.tools import dashboard_card_describe as describe_mod

from ._component_core import ws_result

__all__ = [
    "MINIMAL_DOM",
    "CardIndex",
    "assert_described_without_a_form",
    "card_description",
    "card_file",
    "card_name",
    "card_source",
    "constrained_core",
    "counted_context_calls",
    "cc",
    "cd",
    "custom_cards",
    "dcw",
    "definitions",
    "describe_mod",
    "fresh_card_state",
    "frontend_strings",
    "frontend_text",
    "page_scripts",
    "kept_memory",
    "not_in_the_editor",
    "page_cards",
    "real_definitions",
    "real_dom",
    "stalled_card_refresh",
]

# What the describe sandbox needs of linkedom to run a card file. The tests
# that need the real DOM take the bundled one (``real_dom``).
MINIMAL_DOM = """
globalThis.__linkedom = {
  HTMLElement: class HTMLElement {},
  parseHTML: () => ({document: {}, customElements: {define() {}}}),
};
"""

_I18N = "ui.panel.lovelace.editor.card."


def frontend_strings() -> dict[str, str]:
    """The English lovelace strings the installed frontend ships."""
    translations = hass_frontend.where() / "static" / "translations" / "lovelace"
    [path] = (
        p
        for p in translations.glob("en-*.json")
        if re.fullmatch(r"en-[0-9a-f]+\.json", p.name)
    )
    strings: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    return strings


def frontend_text(text_key: str, **values: str) -> str:
    """The installed frontend's English text for ``text_key``, its ``{name}``
    placeholders filled, ICU's doubled quotes made single."""
    translations = hass_frontend.where() / "static" / "translations"
    [path] = (
        p
        for p in translations.glob("en-*.json")
        if re.fullmatch(r"en-[0-9a-f]+\.json", p.name)
    )
    strings = json.loads(path.read_text(encoding="utf-8"))
    text: str = strings[text_key].replace("''", "'")
    for name, value in values.items():
        text = text.replace("{" + name + "}", value)
    return text


def not_in_the_editor(key: str) -> str:
    """What the frontend's card editor says of a key it does not take."""
    heading = frontend_text("ui.errors.config.visual_editor_not_supported")
    return f"{heading}: " + frontend_text("ui.errors.config.key_not_expected", key=key)


def card_name(card_type: str) -> str:
    """The name the installed frontend gives a built-in card type."""
    return frontend_strings()[f"{_I18N}{card_type}.name"]


def card_description(card_type: str) -> str:
    """The description the installed frontend gives a built-in card type."""
    return frontend_strings()[f"{_I18N}{card_type}.description"]


def real_definitions() -> cd.CardDefinitions:
    """The card index of the installed frontend (its engine stops with the test)."""
    return cd.CardDefinitions(hass_frontend.where())


@pytest.fixture
def definitions() -> cd.CardDefinitions:
    """The card index of the installed frontend."""
    return real_definitions()


def card_file(path: Path, tag: str, set_config: str = "") -> Path:
    """A custom card's resource file: ``tag`` is registered, ``setConfig`` runs
    ``set_config`` (JavaScript over ``c``, the config)."""
    path.write_text(
        f"class Card extends HTMLElement {{ setConfig(c) {{ {set_config} }} }}\n"
        f"customElements.define({tag!r}, Card);\n",
        encoding="utf-8",
    )
    return path


def card_source(tag: str, *members: str) -> str:
    """A custom card element ``tag`` whose class body is ``members``."""
    name = tag.replace("-", "_")
    body = "\n".join(members)
    return (
        f"class {name} extends HTMLElement {{\n{body}\n}}\n"
        f"customElements.define({tag!r}, {name});\n"
    )


def kept_memory(size: int) -> str:
    """JavaScript that keeps about ``size`` bytes of the page's memory, in parts
    QuickJS takes 1.4 MB for."""
    parts = int(size / 1.4 / 1024 / 1024)
    part = "new Array(65536).fill(0)"
    return f"globalThis.kept = Array.from({{ length: {parts} }}, () => {part});"


def assert_described_without_a_form(described: dict[str, Any] | None) -> None:
    """A card with no editor form lists no fields and claims no coverage."""
    assert described is not None
    assert described["fields"] is None
    assert "field_coverage" not in described
    assert "note" not in described


def real_dom() -> str:
    """core-js and linkedom as the component runs them: the bundle's scripts."""
    missing = [
        page_scripts.bundled(s).name
        for s in page_scripts.SCRIPTS
        if not page_scripts.bundled(s).is_file()
    ]
    if missing:
        pytest.fail(
            f"The component bundle has no {', '.join(missing)}; build it with "
            "`uv run --locked python scripts/bundle_component.py --check --archives build`"
        )
    return page_scripts.read_bundled()


@pytest.fixture
def page_cards() -> Iterator[cc.CustomCards]:
    """The cards a saved dashboard is checked on: the real DOM and the frontend's
    card creation, no resources yet. Leaving closes the page."""
    custom = cc.CustomCards(real_dom())
    try:
        yield custom
    finally:
        custom.close()


@pytest.fixture
def custom_cards() -> Iterator[cc.CustomCards]:
    """The custom cards of a dashboard's resources; leaving closes every sandbox."""
    custom = cc.CustomCards(MINIMAL_DOM)
    try:
        yield custom
    finally:
        custom.refresh([])


@pytest.fixture
def fresh_card_state() -> Iterator[None]:
    """Each test starts and ends without cached cards or a failed refresh."""
    cd.reset_card_definitions_state()
    cc.reset_custom_cards_state()
    try:
        yield
    finally:
        cd.reset_card_definitions_state()
        cc.reset_custom_cards_state()


class FrontendLocation:
    """A spy on ``hass_frontend.where()`` that calls through to the real one.

    The index build asks ``where()`` for the frontend. ``hold`` keeps that
    question waiting until ``release``; ``unreadable`` and ``without_cards``
    make the answer a failure the installed frontend cannot be made to give.
    """

    def __init__(self, without_cards: Path) -> None:
        self._where: Callable[[], Path] = hass_frontend.where
        self._empty = without_cards
        self._gate = threading.Event()
        self._gate.set()
        self._unreadable = False
        self._empty_answer = False
        self.calls = 0

    def where(self) -> Path:
        self.calls += 1
        self._gate.wait()
        if self._unreadable:
            raise OSError("the frontend files cannot be read")
        return self._empty if self._empty_answer else self._where()

    def hold(self) -> None:
        self._gate.clear()

    def release(self) -> None:
        self._gate.set()

    def unreadable(self) -> None:
        self._unreadable = True

    def without_cards(self) -> None:
        self._empty_answer = True

    def readable(self) -> None:
        self._unreadable = self._empty_answer = False


class CardIndex:
    """What a test of the shared card index watches: the frontend lookups and
    the QuickJS runtime checks (a call-through spy on the real check)."""

    def __init__(self, location: FrontendLocation, runtime: AsyncMock) -> None:
        self.frontend = location
        self.runtime = runtime


@pytest.fixture
async def card_index(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fresh_card_state: None,
) -> AsyncIterator[CardIndex]:
    """The component's card index over the real frontend, not built yet.

    The runtime check is the real one (QuickJS is installed in the dev group, so
    it answers without downloading); the spy only counts its awaits.
    """
    location = FrontendLocation(tmp_path / "no-frontend")
    monkeypatch.setattr(hass_frontend, "where", location.where)
    runtime = AsyncMock(wraps=cd.async_ensure_runtime)
    monkeypatch.setattr(cd, "async_ensure_runtime", runtime)
    try:
        yield CardIndex(location, runtime)
    finally:
        location.release()
        await hass.async_block_till_done(wait_background_tasks=True)


@contextmanager
def constrained_core(
    monkeypatch: pytest.MonkeyPatch, root: Path, constraints: str
) -> Iterator[None]:
    """Home Assistant's package constraints are ``constraints``."""
    (root / "package_constraints.txt").write_text(constraints, encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(homeassistant, "__file__", str(root / "__init__.py"))
        yield


class _HeldRead:
    """The bundled page scripts. The custom card refresh's read, the first one
    made while it runs, waits until ``released`` is set; the built-in cards'
    page reads them before it starts and after."""

    def __init__(self) -> None:
        self._read = page_scripts.read_bundled
        self.released = threading.Event()
        self._reads = itertools.count()

    def __call__(self) -> str:
        refreshing = cc.custom_load_status(None)["state"] == "loading"
        if refreshing and next(self._reads) == 0:
            self.released.wait()
        return self._read()


@pytest.fixture
async def stalled_card_refresh(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    monkeypatch: pytest.MonkeyPatch,
    fresh_card_state: None,
) -> AsyncIterator[None]:
    """A dashboard resource names a custom card, and the refresh of custom cards
    is running and not finishing: it is still reading the bundled page scripts."""
    held = _HeldRead()
    monkeypatch.setattr(page_scripts, "read_bundled", held)
    assert await async_setup_component(hass, "lovelace", {})
    ws = await hass_ws_client(hass)
    await ws_result(
        ws, "lovelace/resources/create", res_type="module", url="/local/card.js"
    )
    try:
        yield
    finally:
        held.released.set()
        await hass.async_block_till_done(wait_background_tasks=True)


InstallCustomCard = Callable[..., Awaitable[None]]


@pytest.fixture
async def installed_custom_card(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    fresh_card_state: None,
) -> AsyncIterator[InstallCustomCard]:
    """``install(tag, set_config="")``: a custom card file under ``www`` that a
    dashboard resource names. Leaving unloads every card the component loaded."""
    assert await async_setup_component(hass, "lovelace", {})
    ws = await hass_ws_client(hass)
    www = Path(hass.config.path("www"))

    async def install(tag: str, set_config: str = "") -> None:
        def write() -> None:
            www.mkdir(parents=True, exist_ok=True)
            card_file(www / f"{tag}.js", tag, set_config)

        await hass.async_add_executor_job(write)
        await ws_result(
            ws, "lovelace/resources/create", res_type="js", url=f"/local/{tag}.js"
        )

    try:
        yield install
    finally:
        for resource in await ws_result(ws, "lovelace/resources"):
            await ws_result(ws, "lovelace/resources/delete", resource_id=resource["id"])
        await cc.async_get_custom_cards(hass, timeout=10)
        await hass.async_block_till_done(wait_background_tasks=True)


@contextmanager
def counted_context_calls(
    monkeypatch: pytest.MonkeyPatch, *methods: str
) -> Iterator[list[str]]:
    """Each call to one of ``methods`` on a quickjs context created meanwhile."""
    import quickjs

    context_type = quickjs.Context
    calls: list[str] = []

    class Counted:
        def __init__(self) -> None:
            self.context = context_type()

        def __getattr__(self, name: str) -> Any:
            attribute = getattr(self.context, name)
            if name not in methods:
                return attribute

            def counting(*args: Any) -> Any:
                calls.append(name)
                return attribute(*args)

            return counting

    with monkeypatch.context() as patch:
        patch.setattr(quickjs, "Context", Counted)
        yield calls
