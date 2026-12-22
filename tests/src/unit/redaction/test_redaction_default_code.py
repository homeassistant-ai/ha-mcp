"""A lock's or alarm panel's default code stays on the server while redact_secrets is on.

Core keeps the code that opens a lock or disarms an alarm panel in the
entity's registry options, in plain text, and returns it with the entry. The
server is the real one, called over MCP as a client calls it; Core's entity
registry holds the code.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import homeassistant.components
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import REDACTED_SET

from .._automation_core import entity_id_of, load_automations_file
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._config_writes import automation_tools
from .._real_server import build_server
from .._redaction_registry import clean_registry as clean_registry
from ..registry._expose_faults import expose_raises

CODE = "code-4711"
NEW_CODE = "code-0815"


def _core_code_domains() -> list[str]:
    """The entity domains whose Core module reads CONF_DEFAULT_CODE from the
    entity's registry options: a new one runs every test here."""
    components = Path(homeassistant.components.__file__).parent
    # shortcut: a text scan, so a reader that names the option another way escapes it.
    return sorted(
        module.parent.name
        for module in components.glob("*/*.py")
        if "registry_entry.options" in (text := module.read_text(encoding="utf-8"))
        and "CONF_DEFAULT_CODE" in text
    )


CODE_DOMAINS = _core_code_domains()


def test_core_keeps_a_code_in_the_entity_options_of_some_domain() -> None:
    """An empty scan would leave every test that takes a door uncollected."""
    assert CODE_DOMAINS


@pytest.fixture(params=CODE_DOMAINS)
async def door(
    request: pytest.FixtureRequest,
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
) -> str:
    """A lock or an alarm panel whose default code the user set."""
    domain = request.param
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "homeassistant", {})
    entry = entity_registry.async_get_or_create(
        domain, "test", "front", suggested_object_id="front_door"
    )
    entity_registry.async_update_entity_options(
        entry.entity_id, domain, {"default_code": CODE}
    )
    hass.states.async_set(entry.entity_id, "locked")
    return entry.entity_id


def _domain(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


def _code(entity_id: str, code: str) -> dict[str, Any]:
    return {_domain(entity_id): {"default_code": code}}


async def _call(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    *,
    redact: bool = True,
    refused: bool = False,
) -> tuple[str, Any]:
    """``tool`` over MCP: the text the client reads, and the structured content.

    The call must fail as an MCP error exactly when ``refused``.
    """
    monkeypatch.setenv("REDACT_SECRETS", "true" if redact else "false")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")
    monkeypatch.setenv("ENABLE_CODE_MODE", "true")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    (block,) = result.content
    assert result.is_error is refused, block.text
    return str(block.text), result.structured_content


def _stored(entity_registry: er.EntityRegistry, entity_id: str) -> Any:
    entry = entity_registry.async_get(entity_id)
    assert entry is not None
    return entry.options[_domain(entity_id)]["default_code"]


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_the_code_is_shown_only_with_redaction_off(
    core_client: HomeAssistantClient,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    text, _ = await _call(
        core_client, monkeypatch, "ha_get_entity", {"entity_id": door}, redact=redact
    )

    assert (CODE in text) is not redact
    assert (REDACTED_SET in text) is redact


# The helper listing runs the installed frontend's Helpers page code.
@pytest.mark.usefixtures("fresh_card_state")
@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_the_helper_list_shows_the_code_only_with_redaction_off(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    """A template lock or alarm panel is a helper: the list carries its
    entity's registry row, options included."""
    helper = MockConfigEntry(domain="template", title="Front door", options={})
    helper.add_to_hass(hass)
    entity_registry.async_update_entity(door, config_entry_id=helper.entry_id)

    text, structured = await _call(
        component_core_client,
        monkeypatch,
        "ha_config_list_helpers",
        {"helper_type": "template"},
        redact=redact,
    )

    ((row,),) = [record["entities"] for record in structured["helpers"]]
    assert row["options"] == _code(door, REDACTED_SET if redact else CODE)
    assert (CODE in text) is not redact


async def test_code_mode_gets_the_entry_already_redacted(
    core_client: HomeAssistantClient,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its code can return the code alone, where no key names it any more."""
    code = (
        "reply = await ws_send("
        f"{{'type': 'config/entity_registry/get', 'entity_id': {door!r}}})\n"
        f"reply['result']['options'][{_domain(door)!r}]['default_code']"
    )

    _, structured = await _call(
        core_client,
        monkeypatch,
        "ha_manage_custom_tool",
        {"code": code, "justification": "unit test"},
    )

    assert structured["data"]["result"] == REDACTED_SET


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_a_new_code_is_stored_and_shown_only_with_redaction_off(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    """The answer lists the change as text beside the entry it returns."""
    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_set_entity",
        {"entity_id": door, "options": _code(door, NEW_CODE)},
        redact=redact,
    )

    assert _stored(entity_registry, door) == NEW_CODE
    assert (NEW_CODE in text) is not redact


async def test_an_error_after_the_code_changed_does_not_show_it(
    core_client: HomeAssistantClient,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error names what landed before the exposure failed: the new code
    among the options and in the entry."""
    expose_raises(monkeypatch)

    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_set_entity",
        {
            "entity_id": door,
            "options": _code(door, NEW_CODE),
            "expose_to": {"conversation": True},
        },
        refused=True,
    )

    assert '"options_succeeded"' in text
    assert NEW_CODE not in text


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_a_redacted_code_is_not_written_back(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    """Sending a read back would replace the code, also after redact_secrets
    is turned off again."""
    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_set_entity",
        {"entity_id": door, "options": _code(door, REDACTED_SET)},
        redact=redact,
        refused=True,
    )

    assert f"{_domain(door)}.default_code" in text
    assert _stored(entity_registry, door) == CODE


@pytest.mark.parametrize("removed", [False, True], ids=["changed", "removed"])
async def test_an_edit_backups_diff_does_not_show_the_code(
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    door: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    removed: bool,
) -> None:
    """The diff names the backed-up code as the value a restore would put back:
    on its own once the code changed, inside the domain's options once Core
    holds none for the domain."""
    monkeypatch.setenv("ENABLE_AUTO_BACKUP", "true")
    monkeypatch.setenv("HAMCP_BACKUP_DIR", str(tmp_path / "backups"))
    await _call(
        core_client,
        monkeypatch,
        "ha_set_entity",
        {"entity_id": door, "options": _code(door, NEW_CODE)},
    )
    if removed:
        entity_registry.async_update_entity_options(door, _domain(door), None)
    _, listed = await _call(
        core_client,
        monkeypatch,
        "ha_manage_backup",
        {"scope": "edits", "action": "list"},
    )
    (backup,) = listed["data"]["backups"]

    text, diff = await _call(
        core_client,
        monkeypatch,
        "ha_manage_backup",
        {"scope": "edits", "action": "diff", "backup_name": backup["name"]},
    )

    tail = f"/options/{_domain(door)}" + ("" if removed else "/default_code")
    assert any(op["path"].endswith(tail) for op in diff["data"]["patch"]), text
    assert CODE not in text


@pytest.mark.parametrize("door", CODE_DOMAINS[:1], indirect=True)
async def test_a_code_under_any_options_domain_is_replaced(
    core_client: HomeAssistantClient,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server keeps no list of the domains Core reads a code for, so a
    ``default_code`` under any domain of the options is replaced, in the
    ``updates`` text and in the entry alike."""
    text, structured = await _call(
        core_client,
        monkeypatch,
        "ha_set_entity",
        {"entity_id": door, "options": {"custom_domain": {"default_code": NEW_CODE}}},
    )

    assert "custom_domain" in str(structured["updates"])
    assert NEW_CODE not in text


@pytest.mark.parametrize(
    "variables",
    [
        {"default_code": CODE},
        # A JSON-Patch op's path and value, without its op.
        {"step": {"path": "/options/lock/default_code", "value": CODE}},
        # The shape of an entity's options, without the entity.
        {"options": {"lock": {"default_code": CODE}}},
        # A JSON-Patch op whose path is not rooted at an entity entry.
        {
            "step": {
                "op": "add",
                "path": "/actions/0/data/options/lock/default_code",
                "value": CODE,
            }
        },
        # input_select.set_options data: an entity with a list of options.
        {"data": {"entity_id": "input_select.mode", "options": ["away", CODE]}},
        # An entity whose options hold values that are not a domain's options.
        {"data": {"entity_id": "select.mode", "options": {"lock": None, "x": CODE}}},
    ],
    ids=[
        "key",
        "path-and-value",
        "options-without-entity",
        "unrooted-patch",
        "option-list",
        "option-value",
    ],
)
async def test_an_automations_own_default_code_key_stays_readable(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    variables: dict[str, Any],
) -> None:
    """Only the place Core keeps the code is redacted: a key of the same name
    the user chose elsewhere is theirs, and a read of it can be written back."""
    await automation_tools(hass, core_client, monkeypatch)
    await load_automations_file(
        hass,
        "automations.yaml",
        [
            {
                "id": "own_key",
                "alias": "Own key",
                "variables": variables,
                "triggers": [{"trigger": "event", "event_type": "own_key"}],
                "actions": [],
            }
        ],
    )

    text, _ = await _call(
        core_client,
        monkeypatch,
        "ha_config_get_automation",
        {"entity_id": entity_id_of(hass, "own_key")},
    )

    assert CODE in text


@pytest.mark.parametrize("redact", [True, False], ids=["on", "off"])
async def test_the_usage_log_does_not_keep_the_code(
    core_client: HomeAssistantClient,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
    redact: bool,
) -> None:
    """ha_report_issue returns the usage log and puts its errors in an issue
    body: neither the code sent nor the one in the error's entry stays there,
    with redact_secrets off as well."""
    expose_raises(monkeypatch)
    await _call(
        core_client,
        monkeypatch,
        "ha_set_entity",
        {
            "entity_id": door,
            "options": _code(door, NEW_CODE),
            "expose_to": {"conversation": True},
        },
        redact=redact,
        refused=True,
    )

    text, _ = await _call(
        core_client, monkeypatch, "ha_report_issue", {}, redact=redact
    )

    assert "options_succeeded" in text
    assert NEW_CODE not in text
