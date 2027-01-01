"""The backup engine's rules for a domain, each at the ``DomainHandler`` seam.

``jar`` is a domain of this file's own, kept in a dict, that sets every
optional field of ``DomainHandler``; the real domains' tests cover what each
puts there. A jar is ``{"id": ..., "holds": ...}``.
"""

from __future__ import annotations

import ast
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import pytest

from ha_mcp import backup_engine, backup_handlers, config
from ha_mcp import backup_manager as bm
from ha_mcp.backup_engine.base import BackupManagerBase
from ha_mcp.backup_engine.errors import (
    BackupCaptureSkipped,
    BackupRestoreError,
    InvalidBackupSnapshotError,
    MandatoryBackupError,
)
from ha_mcp.backup_engine.handlers import (
    DomainHandler,
    HandlerFamily,
    LegacyStore,
    Replacement,
)
from ha_mcp.client.rest_client import HomeAssistantError

from .._backup_core import backup_settings as backup_settings
from .._backup_core import place_snapshot


class Shelf:
    """The jars, and what the engine asked the domain to do."""

    def __init__(self) -> None:
        self.jars: dict[str, dict[str, Any]] = {"plum": {"id": "plum", "holds": "jam"}}
        self.calls: list[str] = []
        self.legacy = {"old.bak": "jelly"}

    async def fetch(self, _client: Any, jar: str) -> dict[str, Any] | None:
        self.calls.append(f"fetch {jar}")
        held = self.jars.get(jar.removeprefix("@"))
        return None if held is None else dict(held)

    async def restore(self, _client: Any, jar: str, held: Any) -> dict[str, Any]:
        self.calls.append(f"restore {jar}")
        # The legacy store holds text, not a jar.
        self.jars[jar] = (
            {"id": jar, "holds": held} if isinstance(held, str) else dict(held)
        )
        return {"put_back": jar}

    async def recreate(
        self, _client: Any, jar: str, held: Any, replacement: Replacement
    ) -> dict[str, Any]:
        if (known := await replacement.read()) is not None:
            return {"put_back": known}
        self.calls.append(f"recreate {jar}")
        self.jars[f"{jar}2"] = {**held, "id": f"{jar}2"}
        await replacement.record(f"{jar}2")
        return {"put_back": f"{jar}2"}

    async def is_alias(self, _client: Any, jar: str) -> bool:
        return jar.startswith("@")

    @asynccontextmanager
    async def write_guard(
        self, _manager: BackupManagerBase, _client: Any, jar: str
    ) -> AsyncIterator[None]:
        self.calls.append(f"hold {jar}")
        yield
        self.calls.append(f"release {jar}")

    @asynccontextmanager
    async def restore_guard(
        self, _manager: BackupManagerBase, _client: Any, data: dict[str, Any]
    ) -> AsyncIterator[None]:
        self.calls.append(f"lock {data['entity_id']}")
        yield
        self.calls.append(f"unlock {data['entity_id']}")

    async def for_snapshot(self, handler: DomainHandler, _client: Any) -> DomainHandler:
        self.calls.append("for_snapshot")
        return handler

    @staticmethod
    def validate(data: dict[str, Any]) -> str:
        if data["config"]["holds"] == "mould":
            raise InvalidBackupSnapshotError("the jar went bad")
        jar: str = data["config"]["id"]
        return jar

    @staticmethod
    def stored_config(data: dict[str, Any]) -> Any:
        return {**data["config"], "holds": data["config"]["holds"].removeprefix("v1:")}

    async def safety_target(self, _client: Any, _jar: str, held: Any) -> str | None:
        return held["id"] if held["id"] in self.jars else None

    async def live_target(self, _client: Any, _jar: str, held: Any) -> str:
        jar: str = held["id"]
        return jar

    async def compare(self, _client: Any, data: dict[str, Any], current: Any) -> Any:
        data["warnings"] = ["compared"]
        return current

    @staticmethod
    def failure(
        step: str, err: BaseException, apply_status: Any
    ) -> BackupRestoreError | None:
        return BackupRestoreError(
            f"{step} failed", apply_status=apply_status, reason=type(err).__name__
        )

    async def old_entries(self, _client: Any) -> tuple[list[dict[str, Any]], None]:
        return [{"filename": n, "file_path": "plum"} for n in self.legacy], None

    async def old_entry(self, _client: Any, filename: str) -> dict[str, Any]:
        if filename not in self.legacy:
            raise FileNotFoundError(filename)
        return {
            "content": self.legacy[filename],
            "file_path": "plum",
            "path_ambiguous": False,
        }

    async def old_live(self, _client: Any, jar: str) -> str:
        holds: str = self.jars[jar]["holds"]
        return holds

    def handler(self) -> DomainHandler:
        return DomainHandler(
            "jar",
            self.fetch,
            self.restore,
            normalize_id=str.lower,
            stored_ids=lambda jar: (jar, f"jar.{jar}"),
            is_alias=self.is_alias,
            snapshot_identity=lambda _jar, held: str(held["id"]),
            kind="jar",
            write_guard=self.write_guard,
            for_snapshot=self.for_snapshot,
            validate_snapshot=self.validate,
            stored_config=self.stored_config,
            restore_guard=self.restore_guard,
            safety_target=self.safety_target,
            forces_safety_backup=True,
            probe_target=True,
            safety_missing=lambda: MandatoryBackupError("the jar is gone"),
            recreate=self.recreate,
            restore_failure=self.failure,
            restored_outcome=lambda result, jar: {"moved": (jar, result["put_back"])},
            gone_label=lambda held: f"the {held['holds']}",
            stable_ids=True,
            live_target=self.live_target,
            compare=self.compare,
            legacy=LegacyStore(self.old_entries, self.old_entry, self.old_live),
        )


@pytest.fixture
def shelf() -> Shelf:
    return Shelf()


Build = Callable[..., bm.BackupManager]


@pytest.fixture
def build(shelf: Shelf, backup_settings: config.Settings) -> Build:
    """The engine with only the ``jar`` domain, some of its fields replaced."""

    def manager(**parts: Any) -> bm.BackupManager:
        engine = bm.BackupManager(backup_settings, None)
        engine.register(replace(shelf.handler(), **parts))
        return engine

    return manager


async def _capture(manager: bm.BackupManager, jar: str = "plum") -> str:
    path = await manager.maybe_snapshot("jar", jar, force=True)
    assert path is not None
    return path.name


def test_the_test_domain_sets_every_optional_field(shelf: Shelf) -> None:
    """A field added to the seam and not set by ``jar`` fails this."""
    handler = shelf.handler()
    unset = [f.name for f in fields(handler) if not getattr(handler, f.name)]
    assert unset == []


@pytest.mark.parametrize(
    "parts", [{"forces_safety_backup": False}, {"snapshot_identity": None}]
)
def test_rules_that_need_each_other_are_refused_apart(
    shelf: Shelf, parts: dict[str, Any]
) -> None:
    """``recreate`` would take over every restore made without a safety backup,
    and an alias without an identity would file snapshots under the alias."""
    with pytest.raises(ValueError, match=" needs "):
        replace(shelf.handler(), **parts)


# --- capture ----------------------------------------------------------------
async def test_a_snapshot_is_filed_under_the_normalized_id_with_the_domains_kind(
    build: Build,
) -> None:
    manager = build()

    name = await _capture(manager, "PLUM")

    data = manager.read_snapshot(name)
    assert name.startswith("jar.plum.")
    assert (data["entity_id"], data["kind"]) == ("plum", "jar")


async def test_an_alias_is_filed_under_the_id_its_config_names(build: Build) -> None:
    assert (await _capture(build(), "@plum")).startswith("jar.plum.")


async def test_a_write_holds_the_domains_guard(build: Build, shelf: Shelf) -> None:
    async with build().write_guard("jar", "plum"):
        shelf.calls.append("write")
    assert shelf.calls == ["hold plum", "write", "release plum"]


async def test_a_by_design_skip_tells_the_caller_why(
    build: Build, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing to back up is not a failed fetch, so it is no WARNING."""

    async def nothing(_client: Any, _jar: str) -> Any:
        raise BackupCaptureSkipped("the jar is empty", "empty")

    reasons: list[str] = []
    await build(fetch=nothing).maybe_snapshot(
        "jar", "plum", force=True, skip_reasons=reasons
    )

    assert reasons == [
        "No pre-write backup of jar:plum was taken: the jar is empty",
    ]
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


# --- history ----------------------------------------------------------------
async def test_a_domain_that_identifies_snapshots_itself_overrules_name_and_header(
    build: Build,
) -> None:
    """Listing, deletion and rotation all count a file filed under an alias."""
    manager = build()
    place_snapshot(
        manager.backup_dir,
        "jar.alias.20200101_000000.yaml",
        "alias",
        domain="jar",
        held={"id": "plum", "holds": "old"},
    )

    (row,) = manager.list_snapshots(domain="jar", entity_id="plum")
    assert row["entity_id"] == "plum"
    for _ in range(manager.retain_per_entity):
        await _capture(manager)

    assert "jar.alias.20200101_000000.yaml" not in [
        row["name"] for row in manager.list_snapshots()
    ]


@pytest.mark.parametrize("domain", ["jar", None])
async def test_a_filter_takes_every_id_the_domain_stores_for_it(
    build: Build, domain: str | None
) -> None:
    manager = build(is_alias=None, snapshot_identity=None)
    place_snapshot(
        manager.backup_dir,
        "jar.jar.plum.20200101_000000.yaml",
        "jar.plum",
        domain="jar",
    )

    rows = manager.list_snapshots(domain=domain, entity_id="plum")

    assert [row["entity_id"] for row in rows] == ["jar.plum"]


# --- restore ----------------------------------------------------------------
async def test_a_restore_runs_the_domains_rules_in_order(
    build: Build, shelf: Shelf, backup_settings: config.Settings
) -> None:
    """The guard is held around the target's probe, the safety backup (taken
    although auto-backup is off) and the write."""
    manager = build()
    name = await _capture(manager)
    backup_settings.enable_auto_backup = False
    shelf.jars["plum"]["holds"] = "honey"
    shelf.calls.clear()

    result = await manager.restore_snapshot(name)

    assert shelf.calls == [
        "for_snapshot",
        "lock plum",
        "fetch plum",
        "fetch plum",
        "restore plum",
        "unlock plum",
    ]
    assert result["moved"] == ("plum", "plum")
    safety = manager.read_snapshot(result["safety_backup"])
    assert safety["config"]["holds"] == "honey"


async def test_a_restore_takes_the_config_an_older_snapshot_stands_for(
    build: Build, shelf: Shelf
) -> None:
    manager = build()
    old = place_snapshot(
        manager.backup_dir,
        "jar.plum.20200101_000000.yaml",
        "plum",
        domain="jar",
        held={"id": "plum", "holds": "v1:cider"},
    )

    await manager.restore_snapshot(old.name)

    assert shelf.jars["plum"]["holds"] == "cider"


async def test_an_absent_item_is_recreated_once_not_restored(
    build: Build, shelf: Shelf
) -> None:
    """A repeat, also from a restarted server, learns what the first created."""
    manager = build()
    name = await _capture(manager)
    del shelf.jars["plum"]

    result = await manager.restore_snapshot(name)

    again = await build().restore_snapshot(name)

    assert shelf.calls.count("recreate plum") == 1
    assert "restore plum" not in shelf.calls
    assert result["safety_backup"] is None
    assert result["moved"] == again["moved"] == ("plum", "plum2")


async def test_a_snapshot_the_domain_refuses_changes_nothing(
    build: Build, shelf: Shelf
) -> None:
    manager = build()
    bad = place_snapshot(
        manager.backup_dir,
        "jar.plum.20200101_000000.yaml",
        "plum",
        domain="jar",
        held={"id": "plum", "holds": "mould"},
    )

    with pytest.raises(BackupRestoreError, match="snapshot_validation") as refused:
        await manager.restore_snapshot(bad.name)
    with pytest.raises(InvalidBackupSnapshotError, match="went bad"):
        await manager.diff_snapshot(bad.name)

    assert refused.value.outcome["apply_status"] == "not_applied"
    assert refused.value.outcome["entity_id"] == "plum"
    assert "restore plum" not in shelf.calls


async def test_a_failed_step_is_reported_in_the_domains_words(
    build: Build, shelf: Shelf
) -> None:
    async def broken(_client: Any, _jar: str, _held: Any) -> Any:
        raise HomeAssistantError("remote text")

    manager = build(restore=broken)
    name = await _capture(manager)

    with pytest.raises(BackupRestoreError, match=r"^apply failed$") as failed:
        await manager.restore_snapshot(name)

    assert failed.value.outcome["apply_status"] == "unknown"
    assert failed.value.outcome["safety_backup"] is not None


async def test_a_target_missing_from_its_safety_backup_blocks_the_restore(
    build: Build, shelf: Shelf
) -> None:
    """Found by the lookup and gone at the capture: nothing is written."""
    manager = build(probe_target=False, restore_failure=None)
    name = await _capture(manager)

    async def gone(_client: Any, _jar: str) -> None:
        return None

    manager.register(replace(shelf.handler(), fetch=gone, probe_target=False))

    with pytest.raises(BackupRestoreError) as blocked:
        await manager.restore_snapshot(name)

    assert blocked.value.outcome["reason"] == "MandatoryBackupError"
    assert blocked.value.outcome["apply_status"] == "not_applied"
    assert "restore plum" not in shelf.calls


@pytest.mark.parametrize(
    ("parts", "warning"),
    [
        ({}, "the jam no longer exists"),
        ({"gone_label": None}, "jar plum no longer exists"),
        ({"safety_target": None}, "plum no longer exists"),
        ({"safety_target": None, "stable_ids": False}, "nothing was found under plum"),
    ],
    ids=["named", "unnamed", "stable-id", "could-be-renamed"],
)
async def test_a_restore_without_a_safety_backup_says_why(
    build: Build, shelf: Shelf, parts: dict[str, Any], warning: str
) -> None:
    manager = build(
        **{
            "recreate": None,
            "forces_safety_backup": False,
            "probe_target": False,
            "safety_missing": None,
            **parts,
        }
    )
    name = await _capture(manager)
    del shelf.jars["plum"]

    result = await manager.restore_snapshot(name)

    (said,) = result["warnings"]
    assert said.startswith(f"No safety backup was taken: {warning}")


async def test_a_safety_backup_that_holds_another_item_blocks_the_restore(
    build: Build, shelf: Shelf
) -> None:
    async def swapped(_client: Any, _jar: str) -> dict[str, Any]:
        return {"id": "fig", "holds": "figs"}

    unforced: dict[str, Any] = {
        "recreate": None,
        "forces_safety_backup": False,
        "probe_target": False,
        "restore_failure": None,
    }
    manager = build(**unforced)
    name = await _capture(manager)
    manager.register(replace(shelf.handler(), fetch=swapped, **unforced))

    with pytest.raises(BackupRestoreError, match="would hold fig, not plum"):
        await manager.restore_snapshot(name)


# --- diff -------------------------------------------------------------------
async def test_a_diff_follows_the_item_and_compares_as_the_domain_does(
    build: Build, shelf: Shelf
) -> None:
    manager = build(validate_snapshot=None)
    path = place_snapshot(
        manager.backup_dir,
        "jar.renamed.20200101_000000.yaml",
        "renamed",
        domain="jar",
        held={"id": "plum", "holds": "honey"},
        text=False,
    )

    diff = await manager.diff_snapshot(path.name)

    assert diff["kind"] == "dict"
    assert diff["patch"] == [{"op": "replace", "path": "/holds", "value": "honey"}]
    assert diff["warnings"] == ["compared"]


# --- the store from before #1579 --------------------------------------------
async def test_the_legacy_store_belongs_to_the_domain_that_reads_it(
    build: Build, shelf: Shelf
) -> None:
    manager = build()

    entries, warnings = await manager.list_edits_and_legacy(domain="jar")
    diff = await manager.diff_snapshot("legacy:old.bak")
    result = await manager.restore_snapshot("legacy:old.bak", take_safety_backup=False)

    assert [(e["name"], e["domain"]) for e in entries] == [("legacy:old.bak", "jar")]
    assert warnings == []
    assert (diff["domain"], diff["unchanged"]) == ("jar", False)
    assert result["domain"] == "jar"
    assert "restore plum" in shelf.calls


# --- families ---------------------------------------------------------------
async def test_a_family_answers_for_its_pattern_and_lists_what_it_can_name(
    build: Build, shelf: Shelf
) -> None:
    def crate(domain: str) -> DomainHandler | None:
        if not domain.startswith("crate_"):
            return None
        return DomainHandler(domain, shelf.fetch, shelf.restore)

    async def named(_client: Any) -> list[str]:
        return ["crate_a"]

    manager = build()
    manager.register_family(HandlerFamily(crate, named, placeholder="crate_<any>"))

    built = manager.handler_for("crate_b")
    assert built is not None and built.domain == "crate_b"
    assert manager.handler_for("barrel") is None
    assert await manager.supported_domains() == ["crate_a", "jar", "crate_<any>"]


# --- the engine itself ------------------------------------------------------
def test_the_engine_knows_no_domain() -> None:
    """A rule written into the engine for one domain, or an import of a domain
    or a tool, brings back what the seam took out (#3371)."""
    files = [Path(bm.__file__), *Path(backup_engine.__path__[0]).glob("*.py")]
    nodes = [
        node
        for path in files
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
    ]
    engine_modules = {
        "backup_diff",
        "backup_engine",
        "backup_handlers",
        "backup_snapshot_identity",
    }
    imported: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    engine = bm.BackupManager(config.get_global_settings(), None)
    backup_handlers.register_default_handlers(engine)
    strings = {
        node.value
        for node in nodes
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }

    parts = {part for name in imported for part in name.split(".")}
    assert {part for part in parts if part.startswith("backup_")} == engine_modules
    assert "tools" not in parts
    assert [s for s in strings if engine.handler_for(s) is not None] == []
    assert not [s for s in strings if s.startswith(("helper_", "blueprint_", "group."))]
