"""Human-review regressions of the dashboard card checks, on real Home Assistant Core.

The card index runs on the installed frontend, custom cards in their real
QuickJS sandbox, and the describe tool and the ``dashboard_cards`` command on a
real ``hass``. The optional QuickJS runtime is read from real
``importlib.metadata`` distributions in ``.dist-info`` folders and a Core package
directory holding the constraints, and the unit environment installs the QuickJS
build the component accepts.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from importlib import metadata
from importlib.machinery import ModuleSpec
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.requirements import RequirementsNotFound
from homeassistant.setup import async_setup_component
from packaging.utils import canonicalize_name
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.ha_mcp_tools import card_runtime as runtime
from custom_components.ha_mcp_tools import websocket_api
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_api import invalidate_caps
from ha_mcp.tools.tools_config_dashboards import DashboardConfigTools

from .._card_definitions_core import (
    CardIndex,
    InstallCustomCard,
    card_file,
    cc,
    cd,
    constrained_core,
    describe_mod,
    frontend_text,
    page_scripts,
)
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import custom_cards as custom_cards
from .._card_definitions_core import definitions as definitions
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._card_definitions_core import installed_custom_card as installed_custom_card
from .._card_definitions_core import page_cards as page_cards
from .._card_definitions_core import stalled_card_refresh as stalled_card_refresh
from .._component_core import ws_result

_PER_CARD = 16 * 1024 * 1024  # one sandbox's heap allowance in these tests


def _views(*cards: dict[str, Any]) -> dict[str, Any]:
    return {"views": [{"cards": list(cards)}]}


_PROVIDERS = ("quickjs", "quickjs-ng")


def _distribution(
    root: Path, name: str, version: str, requires: Sequence[str]
) -> metadata.Distribution:
    folder = root / f"{name.replace('-', '_')}-{version}.dist-info"
    folder.mkdir(parents=True)
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    lines.extend(f"Requires-Dist: {requirement}" for requirement in requires)
    (folder / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return metadata.Distribution.at(folder)


@contextmanager
def installed_packages(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    packages: Mapping[str, str],
    *,
    requires: Sequence[str] = (),
) -> Iterator[dict[str, str]]:
    """Only ``packages`` (name: version) provide QuickJS, and the install holds
    one more package that ``requires`` these requirements. The yielded dict is
    the providers installed now: a test adds one to install it."""
    dists = [
        _distribution(root, name, version, ()) for name, version in packages.items()
    ]
    dists.append(_distribution(root, "another-package", "1.0", requires))
    versions: dict[str, str] = {
        str(canonicalize_name(name)): version for name, version in packages.items()
    }
    real_version, real_find_spec = metadata.version, importlib.util.find_spec

    def version(name: str) -> str:
        key = canonicalize_name(name)
        if key in versions:
            return versions[key]
        if key in _PROVIDERS:
            raise metadata.PackageNotFoundError(name)
        return real_version(name)

    def find_spec(name: str, package: str | None = None) -> ModuleSpec | None:
        if name == "quickjs":
            return ModuleSpec(name, None) if set(_PROVIDERS) & set(versions) else None
        return real_find_spec(name, package)

    with monkeypatch.context() as patch:
        patch.setattr(metadata, "version", version)
        patch.setattr(metadata, "distributions", lambda: dists)
        patch.setattr(importlib.util, "find_spec", find_spec)
        yield versions


# --- custom cards ----------------------------------------------------------


def test_a_resource_skipped_for_memory_is_named_in_the_coverage(
    tmp_path: Path, custom_cards: cc.CustomCards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cc, "BUNDLE_MEMORY", _PER_CARD)
    monkeypatch.setattr(cc, "TOTAL_MEMORY", _PER_CARD)  # room for one card
    files = [card_file(tmp_path / f"card-{i}.js", f"card-{i}") for i in range(2)]

    custom_cards.refresh(files)

    assert custom_cards.status() == {
        "state": "partial",
        "resources": [{"resource": str(files[1]), "reason": "memory limit"}],
    }


async def test_a_bundle_without_its_page_scripts_does_not_turn_a_custom_card_into_an_unknown_one(
    hass: HomeAssistant,
    card_index: CardIndex,
    hass_ws_client: WebSocketGenerator,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A component whose bundle was built without its page scripts (a checkout that
    never ran the bundle script) checks no card, and the save says so, and
    why, instead of calling an installed custom card unknown."""
    assert await async_setup_component(hass, "lovelace", {})
    ws = await hass_ws_client(hass)
    monkeypatch.setattr(page_scripts, "BUNDLE", tmp_path / "bundle")
    await ws_result(
        ws, "lovelace/resources/create", res_type="js", url="/local/installed.js"
    )

    [notice] = await cd.async_card_warnings(hass, _views({"type": "custom:installed"}))

    assert "custom:installed" not in notice
    assert "not checked" in notice
    assert "unavailable (the component bundle lacks its page scripts" in notice


@pytest.mark.usefixtures("fresh_card_state")
async def test_a_slow_refresh_still_answers_with_the_published_custom_cards(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await async_setup_component(hass, "lovelace", {})
    published = await cc.async_get_custom_cards(hass, timeout=10)
    assert published is not None
    release = threading.Event()
    refresh = cc.CustomCards.refresh

    def slow_refresh(custom: cc.CustomCards, *args: Any) -> None:
        release.wait(10)
        refresh(custom, *args)

    monkeypatch.setattr(cc.CustomCards, "refresh", slow_refresh)
    try:
        assert await cc.async_get_custom_cards(hass, timeout=0.05) is published
        assert cc.custom_load_status(published)["state"] == "loading"
    finally:
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)


# --- the index ---------------------------------------------------------------


async def test_a_frontend_with_no_cards_is_unavailable_not_an_empty_list(
    card_index: CardIndex, component_core_client: HomeAssistantClient
) -> None:
    card_index.frontend.without_cards()

    with pytest.raises(ToolError) as err:
        await describe_mod.describe_card_response(component_core_client, "tile")

    assert "card definitions are unavailable" in str(err.value)


# --- the editor form as the tool describes it ---------------------------------


async def test_a_blank_card_type_lists_the_cards(
    card_index: CardIndex,
    stalled_card_refresh: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cd, "CUSTOM_WAIT_SECONDS", 0.05)

    result = await describe_mod.describe_card_response(component_core_client, "")

    assert {"tile", "entities"} <= {card["type"] for card in result["card_types"]}


async def test_a_custom_card_without_a_form_says_it_was_not_inspected(
    card_index: CardIndex,
    installed_custom_card: InstallCustomCard,
    component_core_client: HomeAssistantClient,
) -> None:
    await installed_custom_card("example")

    custom = await describe_mod.describe_card_response(
        component_core_client, "custom:example"
    )

    assert custom["fields"] is None
    assert "inspect" in custom["note"]


async def test_describing_a_builtin_card_does_not_load_the_custom_resources(
    card_index: CardIndex,
    stalled_card_refresh: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cd, "CUSTOM_WAIT_SECONDS", 0.05)

    described = await describe_mod.describe_card_response(component_core_client, "tile")
    assert described["name"]
    assert cc.custom_load_status(None)["state"] == "unavailable"

    await describe_mod.describe_card_response(component_core_client, None)
    assert cc.custom_load_status(None)["state"] == "loading"


async def test_the_static_card_guide_comes_with_a_write_only_without_the_component(
    hass: HomeAssistant,
    card_index: CardIndex,
    core_client: HomeAssistantClient,
) -> None:
    """Without ``dashboard_cards`` a caller cannot describe cards, so the write
    carries the static guide; with it the caller has the describe tool."""
    assert await async_setup_component(hass, "lovelace", {})
    tools = DashboardConfigTools(core_client)
    guide = "references/dashboard-cards.md"

    without = await tools.ha_config_set_dashboard(
        url_path="card-guide-a", title="A", config={"views": []}
    )
    websocket_api.async_register_commands(hass)
    invalidate_caps(core_client)
    with_component = await tools.ha_config_set_dashboard(
        url_path="card-guide-b", title="B", config={"views": []}
    )

    assert guide in without["skill_content"]
    assert guide not in with_component["skill_content"]


# --- validating a saved dashboard --------------------------------------------


def test_a_custom_cards_child_is_not_checked_against_the_editor_schema(
    tmp_path: Path, definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    """A wrapper's child is a template the wrapper fills in, so it is neither
    created nor checked against the editor; the same card outside is."""
    page_cards.refresh([card_file(tmp_path / "cfg.js", "config-template-card")])
    child = {"type": "tile", "entity": '${"light.test"}', "vertical": "${true}"}

    wrapped = definitions.validate(
        _views({"type": "custom:config-template-card", "card": child}), page_cards
    )
    plain = definitions.validate(_views(child), page_cards)

    assert wrapped == []
    heading = frontend_text("ui.errors.config.visual_editor_not_supported")
    assert any(
        w.startswith(f"views[0].cards[0] (tile): {heading}: ") and "'vertical'" in w
        for w in plain
    ), plain


def test_a_custom_cards_child_is_only_looked_up_by_its_type(
    tmp_path: Path, definitions: cd.CardDefinitions, page_cards: cc.CustomCards
) -> None:
    """A custom card fills in its child (auto-entities adds the ``entities``)
    or templates it, so the child is not created as written: only its type is
    looked up, unless the type itself is missing or templated."""
    page_cards.refresh([card_file(tmp_path / "auto.js", "auto-entities")])
    templated = {"type": "tyle", "entity": "${'light.x'}"}
    config = _views(
        {"type": "custom:auto-entities", "card": {"title": "Lights on"}},
        {"type": "custom:auto-entities", "card": {"type": "tyle"}},
        {"title": "Missing real type"},
        {"type": "custom:auto-entities", "card": {"type": "entities", "title": "x"}},
        {"type": "custom:auto-entities", "card": templated},
        {"type": "custom:auto-entities", "card": {"type": "${'tyle'}"}},
        {"type": "custom:auto-entities", "card": {"type": "custom:not-installed"}},
    )

    assert definitions.validate(config, page_cards) == [
        "views[0].cards[1].card (tyle): Unknown type: tyle",
        "views[0].cards[2]: No card type configured",
        "views[0].cards[4].card (tyle): Unknown type: tyle",
        (
            "views[0].cards[6].card (custom:not-installed): "
            "Custom element doesn't exist: not-installed."
        ),
    ]


@pytest.mark.parametrize(
    "view", [{"cards": 5}, {"sections": 5}, {"sections": [{"cards": 5}]}]
)
def test_a_malformed_view_does_not_hide_the_other_card_warnings(
    definitions: cd.CardDefinitions, page_cards: cc.CustomCards, view: dict[str, Any]
) -> None:
    config = {"views": [{"cards": [{"type": "tyle"}]}, view]}

    assert definitions.validate(config, page_cards) == [
        "views[0].cards[0] (tyle): Unknown type encountered: tyle"
    ]


# --- the optional QuickJS runtime ---------------------------------------------


def _requirements(monkeypatch: pytest.MonkeyPatch, hass: HomeAssistant) -> AsyncMock:
    """Home Assistant's requirement manager, replaced so that nothing installs."""
    install = AsyncMock()
    monkeypatch.setattr(
        "homeassistant.requirements.async_process_requirements", install
    )
    hass.config.skip_pip = False
    return install


async def test_the_other_quickjs_provider_is_never_replaced(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = _requirements(monkeypatch, hass)

    with (
        installed_packages(monkeypatch, tmp_path, {"quickjs": "1.19.4"}),
        pytest.raises(ValueError, match="already owns the quickjs module"),
    ):
        await runtime.async_ensure_runtime(hass)

    install.assert_not_awaited()


async def test_an_older_pin_nothing_else_needs_moves_to_the_components(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An updated component finds the quickjs-ng its last version installed;
    refusing it would turn the card advice off for every user who had it."""
    install = _requirements(monkeypatch, hass)

    with installed_packages(
        monkeypatch, tmp_path, {"quickjs-ng": "0.16.2.1"}
    ) as installed:

        async def provide(*args: Any, **kwargs: Any) -> None:
            installed["quickjs-ng"] = runtime.QUICKJS_VERSION

        install.side_effect = provide
        await runtime.async_ensure_runtime(hass)

    install.assert_awaited_once_with(
        hass,
        "ha_mcp_tools_dashboard_cards",
        [runtime.QUICKJS_REQUIREMENT],
        is_built_in=False,
    )


@pytest.mark.parametrize(
    "installed", [{}, {"quickjs-ng": "0.16.2.1"}], ids=["missing", "older"]
)
async def test_a_package_that_needs_another_provider_keeps_the_runtime_off(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installed: dict[str, str],
) -> None:
    install = _requirements(monkeypatch, hass)

    with (
        installed_packages(
            monkeypatch, tmp_path, installed, requires=["quickjs-ng==0.16.2.1"]
        ),
        pytest.raises(ValueError, match="another installed package"),
    ):
        await runtime.async_ensure_runtime(hass)

    install.assert_not_awaited()


async def test_home_assistants_constraints_cannot_be_overridden_by_the_runtime(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = _requirements(monkeypatch, hass)

    with (
        constrained_core(monkeypatch, tmp_path, "quickjs-ng==0.0.0\n"),
        installed_packages(monkeypatch, tmp_path / "site", {}),
        pytest.raises(ValueError, match="Home Assistant requires"),
    ):
        await runtime.async_ensure_runtime(hass)

    install.assert_not_awaited()


async def test_a_failed_install_is_the_error(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _requirements(monkeypatch, hass)
    install.side_effect = RuntimeError("no compatible wheel")

    with (
        installed_packages(monkeypatch, tmp_path, {}),
        pytest.raises(RuntimeError, match="no compatible wheel"),
    ):
        await runtime.async_ensure_runtime(hass)

    install.assert_awaited_once_with(
        hass,
        "ha_mcp_tools_dashboard_cards",
        [runtime.QUICKJS_REQUIREMENT],
        is_built_in=False,
    )


async def test_the_runtime_is_ready_once_home_assistant_has_installed_it(
    hass: HomeAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _requirements(monkeypatch, hass)

    with installed_packages(monkeypatch, tmp_path, {}) as installed:

        async def provide(*args: Any, **kwargs: Any) -> None:
            installed["quickjs-ng"] = runtime.QUICKJS_VERSION

        install.side_effect = provide
        await runtime.async_ensure_runtime(hass)

    install.assert_awaited_once()


@pytest.mark.parametrize(
    ("installed", "outcome"),
    [
        ({}, pytest.raises(RequirementsNotFound, match="quickjs-ng")),
        ({"quickjs-ng": runtime.QUICKJS_VERSION}, nullcontext()),
    ],
    ids=["missing", "compatible"],
)
async def test_skip_pip_never_installs_but_allows_a_compatible_provider(
    hass: HomeAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installed: dict[str, str],
    outcome: AbstractContextManager[Any],
) -> None:
    install = _requirements(monkeypatch, hass)
    hass.config.skip_pip = True

    with installed_packages(monkeypatch, tmp_path, installed), outcome:
        await runtime.async_ensure_runtime(hass)

    install.assert_not_awaited()


# --- the installed QuickJS ----------------------------------------------


async def test_the_dev_group_installs_the_quickjs_the_component_accepts(
    hass: HomeAssistant,
) -> None:
    """A dev pin that drifts from the component's makes its own runtime check
    refuse the installed build, so the card tests would run a QuickJS no user gets."""
    await runtime.async_ensure_runtime(hass)


async def test_core_does_not_wait_for_idle_quickjs_threads_when_it_stops(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's exit waits up to ten seconds for threads that are still alive
    (#3569), the shared one quickjs-ng 0.17 starts on import included."""

    def threads() -> set[threading.Thread]:
        return {t for t in threading.enumerate() if t.name.startswith("quickjs-")}

    others = threads()  # the search tests keep some for the whole run
    # Imported again, so its shared thread is one of this test's own.
    monkeypatch.delitem(sys.modules, "quickjs", raising=False)
    await hass.async_add_executor_job(importlib.import_module, "quickjs")
    await runtime.async_ensure_runtime(hass)
    page = await hass.async_add_executor_job(
        runtime.JsRuntime, "f", "function f() { return 1; }"
    )
    started = threads() - others
    assert started
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    for thread in started:
        await hass.async_add_executor_job(thread.join, 5)

    assert not [thread for thread in started if thread.is_alive()]
    page.close()
