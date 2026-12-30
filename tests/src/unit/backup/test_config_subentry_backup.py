"""Backups of config subentry edits and deletions (#2632).

The component returns a subentry's data only when a backup asks for it; the
server restores an existing subentry through its reconfigure flow and a
deleted one through its create flow. Another integration's subentry flows run
in a real ``hass`` and answer as its entry's ``form`` says (like Kitchen
Sink's, a named form keeps the name in the subentry title); the server's
client drives them over Core's API, and the backup manager reads the data
through the real component.
"""

from __future__ import annotations

import asyncio
import errno
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import probatio
import pytest
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigSubentry,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)
from pytest_homeassistant.typing import MockHAClientWebSocket

from ha_mcp import backup_ha_io
from ha_mcp import backup_manager as bm
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import auto_backup
from ha_mcp.tools.config_entry_backup import (
    helper_backup_id,
    removal_backup_domain,
    removal_backup_id,
)
from ha_mcp.tools.tools_integrations import IntegrationTools

from .._backup_core import (
    forget_stored_version,
    replace_in_handler,
    set_stored_version,
)
from .._component_core import ws_result
from .._core_setup import write_secrets

_DOMAIN = "subentry_planes"
DOMAIN_KEY = "helper_config_subentry"
PLANE = {"declination": 30, "azimuth": 180, "modules_power": 1200}


class PlaneFlow(ConfigSubentryFlow):
    """A plane: its fields, a ``name`` that becomes the title when the entry's
    ``form`` is ``named``, a create that aborts for ``aborts``, a last form
    for ``last_step``, a stored ``model`` the integration keeps for
    ``keeps_model``, a reconfigure that ends with its own abort reason for
    ``own_reason``, and one that refuses without saving for ``refuses``. A
    create stores a ``model`` of its own for ``adds_model``, adds the plane
    but answers with an error for ``loses_answer`` (``_adds_model``: both),
    and fails before adding it for ``crashes_for_900_w`` when the plane has
    that power and for ``crashes_beside_another``, while somebody else adds a
    plane with the same values."""

    def _form(self) -> str:
        form: str = self._get_entry().data.get("form", "named")
        return form

    def _schema(self) -> probatio.Schema:
        fields: dict[Any, Any] = {probatio.Required(key): int for key in PLANE}
        if self._form() == "named":
            fields[probatio.Optional("name")] = str
        return probatio.Schema(fields)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if self._form() == "aborts":
            return self.async_abort(reason="api_key_required")
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=self._schema())
        data = dict(user_input)
        if self._form() in ("adds_model", "loses_answer_adds_model"):
            data["model"] = "B"
        title = data.pop("name", "Default name")
        if self._form() == "crashes_for_900_w" and data["modules_power"] == 900:
            raise RuntimeError("the flow got nowhere")
        if self._form() == "crashes_beside_another":
            another = ConfigSubentry(
                data=MappingProxyType(data),
                subentry_type="plane",
                title=title,
                unique_id=None,
            )
            self.hass.config_entries.async_add_subentry(self._get_entry(), another)
            raise RuntimeError("the flow got nowhere")
        # Core adds the subentry, then fails to serialize its answer.
        lost: Any = (
            {"answer": object()} if self._form().startswith("loses_answer") else None
        )
        return self.async_create_entry(
            title=title, data=data, description_placeholders=lost
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure",
                data_schema=self._schema(),
                last_step=self._form() == "last_step",
            )
        data = dict(user_input)
        title = data.pop("name", subentry.title)
        if self._form() == "keeps_model":
            data["model"] = subentry.data["model"]
        if self._form() == "refuses":
            return self.async_abort(reason="planes_locked")
        if self._form() == "own_reason":
            return self.async_update_and_abort(
                self._get_entry(), subentry, data=data, title=title, reason="moved"
            )
        return self.async_update_and_abort(
            self._get_entry(), subentry, data=data, title=title
        )


class PlanesConfigFlow(ConfigFlow):
    VERSION = 1
    MINOR_VERSION = 2

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {"plane": PlaneFlow}


@pytest.fixture
async def planes(hass: HomeAssistant) -> AsyncIterator[None]:
    mock_integration(hass, MockModule(_DOMAIN))
    mock_platform(hass, f"{_DOMAIN}.config_flow")
    with mock_config_flow(_DOMAIN, PlanesConfigFlow):
        assert await async_setup_component(hass, "config", {})
        yield


def _entry(
    hass: HomeAssistant, form: str = "named", **subentries: tuple[str, Any]
) -> MockConfigEntry:
    """Entry ``e1`` with ``{subentry_id: (title, data)}`` planes."""
    entry = MockConfigEntry(
        domain=_DOMAIN,
        entry_id="e1",
        minor_version=PlanesConfigFlow.MINOR_VERSION,
        data={"form": form},
        subentries_data=[
            {
                "subentry_id": subentry_id,
                "subentry_type": "plane",
                "title": title,
                "data": data,
                "unique_id": f"plane {subentry_id}",
            }
            for subentry_id, (title, data) in subentries.items()
        ],
    )
    entry.add_to_hass(hass)
    return entry


def _planes(hass: HomeAssistant) -> dict[str, tuple[str, dict[str, Any]]]:
    """Entry ``e1``'s subentries as Core holds them: ``{id: (title, data)}``."""
    entry = hass.config_entries.async_get_entry("e1")
    assert entry is not None
    return {sid: (sub.title, dict(sub.data)) for sid, sub in entry.subentries.items()}


def _settings(tmp_path: Path, **settings: Any) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            "enable_auto_backup": True,
            "auto_backup_throttle_minutes": 0,
            "auto_backup_retain_per_entity": 5,
            "auto_backup_dir": str(tmp_path),
            **settings,
        }
    )


def _manager(client: HomeAssistantClient, tmp_path: Path, **settings: Any) -> Any:
    return bm.get_backup_manager(client, _settings(tmp_path, **settings))


async def _capture(manager: Any) -> str:
    path = await manager.maybe_snapshot(DOMAIN_KEY, "e1/s1", force=True, mandatory=True)
    assert path is not None
    name: str = path.name
    return name


async def _older_capture(manager: Any) -> str:
    """A snapshot from before the stored version was recorded: it is restored
    through the subentry's flows."""
    name = await _capture(manager)
    forget_stored_version(manager.backup_dir / name)
    return name


def _remove_s1(hass: HomeAssistant) -> None:
    entry = hass.config_entries.async_get_entry("e1")
    assert entry is not None
    assert hass.config_entries.async_remove_subentry(entry, "s1")


def _edit_s1(hass: HomeAssistant, title: str, data: dict[str, Any]) -> None:
    entry = hass.config_entries.async_get_entry("e1")
    assert entry is not None
    hass.config_entries.async_update_subentry(
        entry, entry.subentries["s1"], title=title, data=data
    )


def _spy(client: HomeAssistantClient, name: str) -> Any:
    return patch.object(client, name, wraps=getattr(client, name))


# --- the component's read -------------------------------------------------------
async def test_the_component_sends_subentry_data_only_when_a_backup_asks(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    write_secrets(hass, "k: S3CRET\n")
    MockConfigEntry(
        domain="ollama",
        subentries_data=[
            {
                "subentry_id": "s1",
                "subentry_type": "conversation",
                "title": "Agent",
                "data": {"key": "S3CRET"},
                "unique_id": None,
            }
        ],
    ).add_to_hass(hass)

    listed = await ws_result(
        component_ws, "ha_mcp_tools/config_entries", domain="ollama"
    )
    asked = await ws_result(
        component_ws,
        "ha_mcp_tools/config_entries",
        domain="ollama",
        include_subentry_data=True,
    )

    assert "data" not in listed["entries"][0]["subentries"][0]
    assert asked["entries"][0]["subentries"][0]["data"] == {"key": "**redacted**"}


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"entry_id": "e1", "subentry_id": "s1"}, "e1/s1"),
        ({"entry_id": "e1"}, ""),  # a create has nothing to snapshot
    ],
)
def test_subentry_edits_are_keyed_by_entry_and_subentry(
    kwargs: dict[str, Any], expected: str
) -> None:
    assert helper_backup_id({"helper_type": "config_subentry", **kwargs}) == expected


@pytest.mark.parametrize("named", [{"helper_type": "config_subentry"}, {}])
def test_subentry_deletion_is_keyed_by_entry_and_subentry(
    named: dict[str, str],
) -> None:
    """Also when the caller names only the subentry: the tool removes that
    subentry, so the backup must be the subentry's, not its parent entry's."""
    kwargs = {**named, "target": "e1", "subentry_id": "s1"}
    assert removal_backup_domain(kwargs) == DOMAIN_KEY
    assert removal_backup_id(kwargs) == "e1/s1"


# --- capture --------------------------------------------------------------------
@pytest.mark.usefixtures("planes")
async def test_a_subentry_capture_saves_its_data(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)

    snapshot = manager.read_snapshot(await _capture(manager))

    assert snapshot["config"]["data"] == PLANE
    assert snapshot["config"]["subentry_type"] == "plane"


async def _refusal(manager: Any) -> str:
    with pytest.raises(bm.MandatoryBackupError) as refused:
        await manager.maybe_snapshot(DOMAIN_KEY, "e1/s1", force=True, mandatory=True)
    cause: str = refused.value.safe_cause
    return cause


@pytest.mark.usefixtures("planes")
async def test_a_capture_without_the_component_is_refused(
    hass: HomeAssistant, core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    _entry(hass, s1=("Kitchen", PLANE))

    cause = await _refusal(_manager(core_client, tmp_path))

    assert "not installed or did not answer" in cause


@pytest.mark.usefixtures("planes")
@pytest.mark.parametrize(
    ("secrets", "expected"),
    [
        ("api_key: s3cr3t\n", "redacted values"),
        ("{bad: yaml: [", "scrub is degraded"),
    ],
    ids=["redacted", "degraded"],
)
async def test_redacted_or_unscrubbed_data_never_becomes_a_snapshot(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    secrets: str,
    expected: str,
) -> None:
    """Neither a placeholder nor an unscrubbed secret may become a snapshot."""
    write_secrets(hass, secrets)
    _entry(hass, s1=("Kitchen", {**PLANE, "api_key": "s3cr3t"}))

    cause = await _refusal(_manager(component_core_client, tmp_path / "backups"))

    assert expected in cause


# --- restore ----------------------------------------------------------------------
@pytest.mark.usefixtures("planes")
async def test_an_edited_subentry_is_restored_through_its_reconfigure_flow(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Its recovery point is taken first, and the snapshot title comes back
    through the named form too."""
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _edit_s1(hass, "Renamed", {**PLANE, "modules_power": 900})

    with _spy(component_core_client, "abort_config_subentry_flow") as abort:
        result = await manager.restore_snapshot(name)

    assert result["safety_backup"] is not None
    assert _planes(hass) == {"s1": ("Kitchen", PLANE)}
    abort.assert_not_awaited()


@pytest.mark.usefixtures("planes")
async def test_a_reconfigure_ending_with_the_integrations_own_reason_is_restored(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Core lets a subentry reconfigure end with any abort reason; the
    readback, not the reason, says whether the snapshot came back."""
    _entry(hass, form="own_reason", s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _edit_s1(hass, "Kitchen", {**PLANE, "modules_power": 900})

    await manager.restore_snapshot(name)

    assert _planes(hass) == {"s1": ("Kitchen", PLANE)}


@pytest.mark.usefixtures("planes")
async def test_a_reconfigure_core_ends_without_saving_names_its_reason(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """The readback finds the edit still there, and the failure says how
    Home Assistant ended the flow."""
    _entry(hass, form="refuses", s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    edited = {**PLANE, "modules_power": 900}
    _edit_s1(hass, "Renamed", edited)

    with pytest.raises(bm.BackupRestoreError) as failed:
        await manager.restore_snapshot(name)

    assert failed.value.outcome["verification_status"] == "mismatched"
    assert failed.value.outcome["apply_status"] == "unknown"
    assert "may not have been applied" in str(failed.value)
    assert failed.value.outcome["flow_end"]["reason"] == "planes_locked"
    # Nothing was saved, so the snapshot's title is not put back either.
    assert _planes(hass) == {"s1": ("Renamed", edited)}


@pytest.mark.usefixtures("planes")
@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
async def test_a_subentry_goes_back_as_stored_whatever_its_flow_takes(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    deleted: bool,
) -> None:
    """The flow has no ``model`` field, leaves the unique id alone and aborts a
    create; the stored subentry returns under its own id, which other config can
    refer to."""
    stored = ("Kitchen", {**PLANE, "model": "B"})
    entry = _entry(hass, form="aborts", s1=stored)
    manager = _manager(component_core_client, tmp_path)
    name = await _capture(manager)
    if deleted:
        _remove_s1(hass)
    else:
        _edit_s1(hass, "Renamed", {**PLANE, "model": "C"})
        hass.config_entries.async_update_subentry(
            entry, entry.subentries["s1"], unique_id="moved"
        )

    result = await manager.restore_snapshot(name)

    assert _planes(hass) == {"s1": stored}
    assert entry.subentries["s1"].unique_id == "plane s1"
    assert result["verification_status"] == "matched"
    assert result.get("restore_mode") == ("recreated" if deleted else None)


@pytest.mark.usefixtures("planes")
async def test_a_subentry_of_another_entry_version_goes_through_its_flow(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Its data's layout follows the parent entry's version, and Core migrates
    no single subentry."""
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _capture(manager)
    set_stored_version(manager.backup_dir / name, 1)
    _edit_s1(hass, "Renamed", {**PLANE, "modules_power": 900})

    with _spy(component_core_client, "submit_config_subentry_flow_step") as submit:
        await manager.restore_snapshot(name)

    submit.assert_awaited_once()
    assert _planes(hass) == {"s1": ("Kitchen", PLANE)}


@pytest.mark.usefixtures("planes")
async def test_a_deleted_subentry_is_created_again_with_its_title(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Kitchen Sink's entity (and the conversation agents) keep the name in the
    subentry title, never in data; the named form gets it back."""
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    result = await manager.restore_snapshot(name)

    ((new_id, restored),) = _planes(hass).items()
    assert restored == ("Kitchen", PLANE)
    assert new_id != "s1"
    recreated = result["result"]
    assert recreated["restore_mode"] == "recreated"
    assert (recreated["entity_id"], recreated["original_subentry_id"]) == (
        f"e1/{new_id}",
        "s1",
    )
    # The Settings page reads the outcome itself, not the handler's result.
    assert (result["restore_mode"], result["entity_id"], result["subentry_id"]) == (
        "recreated",
        f"e1/{new_id}",
        new_id,
    )
    assert result["verification_status"] == "matched"


@pytest.mark.usefixtures("planes")
@pytest.mark.parametrize("named", [{"helper_type": "config_subentry"}, {}])
async def test_a_subentry_the_tool_removed_comes_back_from_its_backup(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    named: dict[str, str],
) -> None:
    """The removal's own backup is the subentry's, also when the caller names
    only the subentry: an entry backup holds no subentry to bring back."""
    _entry(hass, s1=("Kitchen", PLANE))
    monkeypatch.setattr(auto_backup, "get_global_settings", lambda: _settings(tmp_path))
    manager = _manager(component_core_client, tmp_path)

    removed = await IntegrationTools(
        component_core_client
    ).ha_remove_helpers_integrations(
        target="e1", subentry_id="s1", confirm=True, **named
    )
    assert _planes(hass) == {}

    (snapshot,) = manager.backup_dir.glob("*.yaml")
    await manager.restore_snapshot(snapshot.name)

    assert removed["success"] is True
    assert list(_planes(hass).values()) == [("Kitchen", PLANE)]


@pytest.mark.usefixtures("planes")
async def test_a_title_no_form_takes_comes_back_with_a_recreated_subentry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Forecast.Solar's plane form has no name field: the user renames the plane
    in Home Assistant, and a create gives it the default name."""
    _entry(hass, form="unnamed", s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    await manager.restore_snapshot(name)

    assert list(_planes(hass).values()) == [("Kitchen", PLANE)]


@pytest.mark.usefixtures("planes")
async def test_a_title_no_form_takes_comes_back_with_an_edited_subentry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    _entry(hass, form="unnamed", s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _edit_s1(hass, "Renamed", {**PLANE, "modules_power": 900})

    await manager.restore_snapshot(name)

    assert _planes(hass) == {"s1": ("Kitchen", PLANE)}


@pytest.mark.usefixtures("planes")
async def test_a_sibling_with_the_same_data_but_another_name_is_not_a_recreation(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Two agents can differ by name alone; the one still present must not
    block restoring the deleted one, and a second restore finds the copy."""
    _entry(hass, s1=("Kitchen", PLANE), s2=("Pantry", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    await manager.restore_snapshot(name)
    with pytest.raises(bm.BackupRestoreError) as again:
        await manager.restore_snapshot(name)

    titles = {sid: title for sid, (title, _) in _planes(hass).items()}
    (kitchen,) = [sid for sid, title in titles.items() if title == "Kitchen"]
    assert sorted(titles.values()) == ["Kitchen", "Pantry"]
    assert again.value.outcome["reason"] == "already_recreated"
    assert again.value.outcome["entity_id"] == f"e1/{kitchen}"


@pytest.mark.usefixtures("planes")
async def test_restoring_a_deleted_subentry_twice_creates_no_second_copy(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """The recreated subentry has a new id, so the snapshot's id stays absent;
    a repeat restore must find the copy instead of adding another."""
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    with _spy(component_core_client, "start_config_subentry_flow") as start:
        await manager.restore_snapshot(name)
        with pytest.raises(bm.BackupRestoreError, match="already created") as again:
            await manager.restore_snapshot(name)

    assert again.value.outcome["reason"] == "already_recreated"
    assert len(_planes(hass)) == 1
    start.assert_awaited_once()


@pytest.mark.usefixtures("planes")
async def test_a_deleted_twin_is_created_again_beside_the_identical_one(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Core allows two identical subentries: the one still there is no sign
    that the deleted one was restored, but the user is told of it."""
    _entry(hass, s1=("Kitchen", PLANE), s2=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    result = await manager.restore_snapshot(name)

    assert list(_planes(hass).values()) == [("Kitchen", PLANE)] * 2
    (warning,) = result["result"]["warnings"]
    assert warning.startswith("e1/s2 already held")


@pytest.mark.usefixtures("planes")
async def test_a_mismatched_recreation_is_reported_and_not_repeated(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """The create flow stored more than the snapshot holds. A repeat, also from
    a restarted server, names that subentry until the user removes it."""
    _entry(hass, form="adds_model", s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    with pytest.raises(bm.BackupRestoreError, match="data or title") as first:
        await manager.restore_snapshot(name)
    restarted = _manager(component_core_client, tmp_path)
    assert restarted is not manager
    with pytest.raises(bm.BackupRestoreError) as again:
        await restarted.restore_snapshot(name)

    assert first.value.outcome["apply_status"] == "applied"
    assert first.value.outcome["verification_status"] == "mismatched"
    assert first.value.outcome["restore_mode"] == "recreated"
    assert again.value.outcome["reason"] == "already_recreated"
    ((kept, _),) = _planes(hass).items()
    assert again.value.outcome["entity_id"] == f"e1/{kept}"


@pytest.mark.usefixtures("planes")
@pytest.mark.parametrize("form", ["loses_answer", "loses_answer_adds_model"])
async def test_a_create_whose_answer_is_lost_is_not_repeated(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    form: str,
) -> None:
    """The subentry was added, but the reply does not say so."""
    _entry(hass, form=form, s1=("Default name", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    with pytest.raises(bm.BackupRestoreError) as lost:
        await manager.restore_snapshot(name)
    with pytest.raises(bm.BackupRestoreError) as again:
        await manager.restore_snapshot(name)

    ((kept, _),) = _planes(hass).items()
    assert lost.value.outcome["apply_status"] == "unknown"
    assert lost.value.outcome["entity_id"] == f"e1/{kept}"
    assert again.value.outcome["reason"] == "already_recreated"


@pytest.mark.usefixtures("planes")
async def test_a_lost_create_is_not_repeated_when_its_data_cannot_be_read(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """The component stops answering once the subentry is there."""
    _entry(hass, form="loses_answer", s1=("Default name", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)
    connect = backup_ha_io.get_connected_ws_client

    async def lost_once_added(*args: Any, **kwargs: Any) -> Any:
        if _planes(hass):
            raise ConnectionError("connection lost")
        return await connect(*args, **kwargs)

    with (
        patch.object(backup_ha_io, "get_connected_ws_client", lost_once_added),
        pytest.raises(bm.BackupRestoreError) as lost,
    ):
        await manager.restore_snapshot(name)
    with pytest.raises(bm.BackupRestoreError) as again:
        await manager.restore_snapshot(name)

    ((kept, _),) = _planes(hass).items()
    assert lost.value.outcome["entity_id"] == f"e1/{kept}"
    assert again.value.outcome["reason"] == "already_recreated"


@pytest.mark.usefixtures("planes")
async def test_a_failed_create_does_not_claim_another_restores_subentry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Two deleted planes restored at once: the one Home Assistant failed was
    not created, so it can be restored again."""
    small = {**PLANE, "modules_power": 900}
    _entry(hass, form="crashes_for_900_w", s1=("Big", PLANE), s2=("Small", small))
    manager = _manager(component_core_client, tmp_path)
    names = []
    for subentry_id in ("s1", "s2"):
        path = await manager.maybe_snapshot(DOMAIN_KEY, f"e1/{subentry_id}", force=True)
        assert path is not None
        forget_stored_version(path)
        names.append(path.name)
    entry = hass.config_entries.async_get_entry("e1")
    assert entry is not None
    for subentry_id in ("s1", "s2"):
        assert hass.config_entries.async_remove_subentry(entry, subentry_id)

    created, failed = await asyncio.gather(
        *(manager.restore_snapshot(name) for name in names), return_exceptions=True
    )

    assert [data for _, data in _planes(hass).values()] == [PLANE]
    assert not isinstance(created, BaseException)
    assert created["restore_mode"] == "recreated"
    assert isinstance(failed, bm.BackupRestoreError)
    assert failed.outcome["entity_id"] == "e1/s2"
    with pytest.raises(bm.BackupRestoreError) as again:
        await manager.restore_snapshot(names[1])
    assert again.value.outcome.get("reason") != "already_recreated"


@pytest.mark.usefixtures("planes")
async def test_a_failed_create_does_not_claim_a_subentry_the_user_added(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Core still has the create's flow open, so it added nothing."""
    _entry(hass, form="crashes_beside_another", s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    with pytest.raises(bm.BackupRestoreError) as failed:
        await manager.restore_snapshot(name)
    with pytest.raises(bm.BackupRestoreError) as again:
        await manager.restore_snapshot(name)

    assert failed.value.outcome["entity_id"] == "e1/s1"
    assert failed.value.outcome["apply_status"] == "not_applied"
    assert again.value.outcome.get("reason") != "already_recreated"
    assert not hass.config_entries.subentries.async_progress()


@pytest.mark.usefixtures("planes")
async def test_a_recreation_that_cannot_be_recorded_warns_of_a_second_copy(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)
    monkeypatch.setattr(
        tempfile, "mkstemp", Mock(side_effect=OSError(errno.ENOSPC, "disk full"))
    )

    result = await manager.restore_snapshot(name)

    assert list(_planes(hass).values()) == [("Kitchen", PLANE)]
    (warning,) = result["result"]["warnings"]
    assert "adds a second copy" in warning


@pytest.mark.usefixtures("planes")
async def test_an_unreadable_record_stops_the_restore_before_it_creates(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)
    (manager.backup_dir / ".recreated").write_text("not a directory")

    with pytest.raises(bm.BackupRestoreError) as refused:
        await manager.restore_snapshot(name)

    assert refused.value.outcome["reason"] == "replacement_unreadable"
    assert refused.value.outcome["apply_status"] == "not_applied"
    assert _planes(hass) == {}


@pytest.mark.usefixtures("planes")
async def test_a_removed_recreation_can_be_restored_again(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """As the refusal of a repeat tells the user to do."""
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)
    first = await manager.restore_snapshot(name)
    entry = hass.config_entries.async_get_entry("e1")
    assert entry is not None
    assert hass.config_entries.async_remove_subentry(entry, first["subentry_id"])

    second = await manager.restore_snapshot(name)

    assert _planes(hass) == {second["subentry_id"]: ("Kitchen", PLANE)}
    assert second["subentry_id"] != first["subentry_id"]


@pytest.mark.usefixtures("planes")
async def test_two_restores_of_a_deleted_subentry_at_once_create_it_once(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Both would otherwise find it missing before either has created it."""
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    results = await asyncio.gather(
        manager.restore_snapshot(name),
        manager.restore_snapshot(name),
        return_exceptions=True,
    )

    assert list(_planes(hass).values()) == [("Kitchen", PLANE)]
    (refused,) = [r for r in results if isinstance(r, BaseException)]
    assert isinstance(refused, bm.BackupRestoreError)
    assert refused.outcome["reason"] == "already_recreated"


@pytest.mark.usefixtures("planes")
async def test_a_missing_parent_entry_is_named_not_treated_as_a_deleted_subentry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    assert await hass.config_entries.async_remove("e1")

    # The restore's safety capture is the first to find the parent gone.
    with (
        _spy(component_core_client, "start_config_subentry_flow") as start,
        pytest.raises(bm.MandatoryBackupError, match="e1 no longer exists"),
    ):
        await manager.restore_snapshot(name)

    start.assert_not_awaited()


@pytest.mark.usefixtures("planes")
async def test_a_field_no_form_offers_must_still_hold_its_stored_value(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Home Assistant marks the last form, so the mismatch is caught before
    anything is submitted and the flow is aborted."""
    _entry(hass, form="last_step", s1=("Kitchen", {**PLANE, "model": "B"}))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    stored = {**PLANE, "model": "A"}
    _edit_s1(hass, "Kitchen", stored)

    with (
        _spy(component_core_client, "abort_config_subentry_flow") as abort,
        pytest.raises(bm.BackupRestoreError) as refused,
    ):
        await manager.restore_snapshot(name)

    assert refused.value.outcome["apply_status"] == "not_applied"
    assert refused.value.outcome["reason"] == "identity_changed"
    assert _planes(hass)["s1"][1] == stored
    abort.assert_awaited_once()


@pytest.mark.usefixtures("planes")
async def test_an_unchanged_field_no_form_offers_does_not_fail_the_restore(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    _entry(hass, form="keeps_model", s1=("Kitchen", {**PLANE, "model": "A"}))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _edit_s1(hass, "Kitchen", {**PLANE, "modules_power": 900, "model": "A"})

    await manager.restore_snapshot(name)

    assert _planes(hass)["s1"][1] == {**PLANE, "model": "A"}


@pytest.mark.usefixtures("planes")
async def test_a_create_flow_that_aborts_is_reported_as_aborted(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Forecast.Solar aborts a second plane without an API key; that is an
    abort, not a missing form."""
    _entry(hass, form="aborts", s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _remove_s1(hass)

    with (
        _spy(component_core_client, "submit_config_subentry_flow_step") as submit,
        pytest.raises(bm.BackupRestoreError) as refused,
    ):
        await manager.restore_snapshot(name)

    assert refused.value.outcome["reason"] == "flow_aborted"
    assert refused.value.outcome["apply_status"] == "not_applied"
    submit.assert_not_awaited()


@pytest.mark.usefixtures("planes")
async def test_a_restore_takes_its_safety_snapshot_whatever_the_settings(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """A reconfigure flow can apply a restore partly, so the pre-restore
    capture is forced (auto-backup off, throttle) and mandatory; a deleted
    subentry has nothing to capture."""
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(
        component_core_client,
        tmp_path,
        enable_auto_backup=False,
        auto_backup_throttle_minutes=60,
    )
    name = await _older_capture(manager)
    _edit_s1(hass, "Kitchen", {**PLANE, "modules_power": 900})

    first = await manager.restore_snapshot(name)
    _edit_s1(hass, "Kitchen", {**PLANE, "modules_power": 800})
    second = await manager.restore_snapshot(name)
    _remove_s1(hass)
    third = await manager.restore_snapshot(name)

    assert first["safety_backup"] and second["safety_backup"]
    safety = manager.read_snapshot(second["safety_backup"])
    assert safety["config"]["data"] == {**PLANE, "modules_power": 800}
    assert third["safety_backup"] is None


@pytest.mark.usefixtures("planes")
async def test_a_subentry_that_reappears_after_an_empty_capture_is_not_edited(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Absent at the safety capture, the subentry has no recovery point; one
    that exists by the time the restore runs must not be reconfigured."""
    _entry(hass, s1=("Kitchen", PLANE))
    manager = _manager(component_core_client, tmp_path)
    name = await _older_capture(manager)
    _edit_s1(hass, "Kitchen", {**PLANE, "modules_power": 900})

    async def absent_at_capture(client: Any, entity_id: str) -> None:
        return None

    replace_in_handler(manager, DOMAIN_KEY, fetch=absent_at_capture)

    with (
        _spy(component_core_client, "start_config_subentry_flow") as start,
        pytest.raises(bm.BackupRestoreError) as refused,
    ):
        await manager.restore_snapshot(name)

    assert refused.value.outcome["reason"] == "entry_still_exists"
    assert _planes(hass)["s1"][1]["modules_power"] == 900
    start.assert_not_awaited()
