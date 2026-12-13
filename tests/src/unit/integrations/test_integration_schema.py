"""ha_get_integration(include_flow=...): an entry's flow, previewed.

The tool starts the entry's options, reconfigure or subentry flow, returns
Home Assistant's step as ``flow_preview`` and aborts the flow; a read without
``include_flow`` starts none (#2987). Every flow below is a mock
integration's, run by Core's flow managers through the server's own client on
a real ``hass``: with the component, Core's own flow tools format the step;
without it, Core's REST flow endpoints serve it raw. A subentry's reconfigure
form with object selectors (#3304): test_issue_3304_subentry_forms.py.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Protocol, cast
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant.auth.models import User
from homeassistant.components import websocket_api
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import llm
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
)

from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.redaction import REDACTED_SET, known_secret_values
from ha_mcp.tools.tools_integrations import (
    IntegrationTools,
    fetch_entry_options_with_status,
)

from .._mock_flow_integration import mock_flow_integration, open_flow_ids
from .._tool_errors import rejected_call_body

_DOMAIN = "schema_demo"
_STRINGS = {
    "options": {
        "step": {"init": {"data_description": {"host": "Device IP."}}},
        "abort": {"not_supported": "{model} has no options."},
    },
}
_MENU = ["basic", "advanced"]
_HOST = vol.Schema({vol.Required("host"): TextSelector()})
_SECRET = vol.Schema(
    {
        vol.Required("host"): TextSelector(),
        vol.Required("api_key"): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)
_INTROSPECT_LOG = "ha_mcp.tools.config_entry_flow_introspect"

OptionsStep = Callable[[OptionsFlow], ConfigFlowResult]
SubentryStep = Callable[[ConfigSubentryFlow], SubentryFlowResult]


def _options(first: OptionsStep) -> type[OptionsFlow]:
    """An options flow whose first step is ``first``."""

    class _Options(OptionsFlow):
        async def async_step_init(
            self, user_input: dict[str, Any] | None = None
        ) -> ConfigFlowResult:
            return first(self)

    return _Options


def _subentry(first: SubentryStep) -> type[ConfigSubentryFlow]:
    class _Subentry(ConfigSubentryFlow):
        async def async_step_user(
            self, user_input: dict[str, Any] | None = None
        ) -> SubentryFlowResult:
            return first(self)

    return _Subentry


def _config_flow(
    options: type[OptionsFlow] | None,
    subentries: dict[str, type[ConfigSubentryFlow]],
) -> type[ConfigFlow]:
    class _Flow(ConfigFlow):
        VERSION = 1

        @classmethod
        @callback
        def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
            return options is not None

        @staticmethod
        @callback
        def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
            assert options is not None
            return options()

        @classmethod
        @callback
        def async_get_supported_subentry_types(
            cls, config_entry: ConfigEntry
        ) -> dict[str, type[ConfigSubentryFlow]]:
            return subentries

    return _Flow


def _form(schema: vol.Schema) -> OptionsStep:
    """An options form of ``schema`` showing the entry's stored options."""

    def first(flow: OptionsFlow) -> ConfigFlowResult:
        return flow.async_show_form(
            step_id="init",
            data_schema=flow.add_suggested_values_to_schema(
                schema, flow.config_entry.options
            ),
        )

    return first


def _menu(flow: OptionsFlow) -> ConfigFlowResult:
    return flow.async_show_menu(step_id="init", menu_options=_MENU)


def _host_form(flow: ConfigSubentryFlow) -> SubentryFlowResult:
    return flow.async_show_form(step_id="user", data_schema=_HOST)


def _not_supported(flow: OptionsFlow) -> ConfigFlowResult:
    return flow.async_abort(
        reason="not_supported", description_placeholders={"model": "X1"}
    )


class Mount(Protocol):
    async def __call__(
        self,
        *,
        options: type[OptionsFlow] | None = None,
        subentries: dict[str, type[ConfigSubentryFlow]] | None = None,
        stored: dict[str, Any] | None = None,
    ) -> MockConfigEntry:
        """Set the integration up and return its entry."""


@pytest.fixture
async def mount(
    hass: HomeAssistant,
    flow_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Mount]:
    """Add a loaded entry of the mock integration whose options and subentry
    flows are the given ones (Core's own flow tool edits only a loaded
    entry's options); Core serves its config API, log levels and (``llm``)
    its own flow tools."""
    for domain in ("config", "logger", "llm"):
        assert await async_setup_component(hass, domain, {})
    mock_flow_integration(hass, _DOMAIN, tmp_path, monkeypatch, _STRINGS)
    mock_integration(
        hass,
        MockModule(
            _DOMAIN,
            async_setup_entry=AsyncMock(return_value=None),
            async_unload_entry=AsyncMock(return_value=None),
        ),
        top_level_files={"translations"},
    )
    with ExitStack() as stack:

        async def add(
            *,
            options: type[OptionsFlow] | None = None,
            subentries: dict[str, type[ConfigSubentryFlow]] | None = None,
            stored: dict[str, Any] | None = None,
        ) -> MockConfigEntry:
            stack.enter_context(
                mock_config_flow(_DOMAIN, _config_flow(options, subentries or {}))
            )
            entry = MockConfigEntry(domain=_DOMAIN, options=stored or {})
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            return entry

        yield add


@pytest.fixture
def tools(flow_client: HomeAssistantClient, mount: Mount) -> IntegrationTools:
    """The tools with the component and without it."""
    return IntegrationTools(flow_client)


@pytest.fixture
def component_tools(
    component_core_client: HomeAssistantClient, mount: Mount
) -> IntegrationTools:
    """The tools with the component, which serves the entry's stored options."""
    return IntegrationTools(component_core_client)


async def _cores_own_options_step(
    hass: HomeAssistant, client: HomeAssistantClient, user: User, entry_id: str
) -> dict[str, Any]:
    """The entry's options step as Core gives it on the route the tools
    take: its own flow tool's answer with the component, its REST flow
    endpoint's without. The flow is aborted again."""
    if "ha_mcp_tools/flow_step" not in hass.data[websocket_api.DOMAIN]:
        step: dict[str, Any] = await client.start_options_flow(entry_id)
        await client.abort_options_flow(step["flow_id"])
        return step
    api = await llm.async_get_api(
        hass,
        llm.LLM_API_HOME_ASSISTANT,
        llm.LLMContext(
            platform="test",
            context=Context(user_id=user.id),
            language="en",
            assistant="conversation",
            device_id=None,
        ),
    )
    result = await api.async_call_tool(
        llm.ToolInput(
            tool_name="config__start_flow",
            # Core's tools name an entry as <domain>:<id>.
            tool_args={"flow_type": "options", "entry_id": f"{_DOMAIN}:{entry_id}"},
        )
    )
    for flow_id in open_flow_ids(hass):
        hass.config_entries.options.async_abort(flow_id)
    assert not result.error, result.data
    return cast("dict[str, Any]", result.data["result"])


def _without_flow_id(step: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in step.items() if key != "flow_id"}


@contextmanager
def _unanswered(client: HomeAssistantClient, name: str) -> Iterator[AsyncMock]:
    """The client's ``name`` gets no answer: the connection is lost."""
    lost = AsyncMock(side_effect=HomeAssistantConnectionError("connection lost"))
    with patch.object(client, name, lost):
        yield lost


# --- the preview -----------------------------------------------------------------


@pytest.mark.parametrize("first", [_form(_HOST), _menu], ids=["form", "menu"])
async def test_an_options_preview_is_cores_own_step_and_leaves_no_flow_open(
    hass: HomeAssistant,
    flow_client: HomeAssistantClient,
    hass_admin_user: User,
    tools: IntegrationTools,
    mount: Mount,
    first: OptionsStep,
) -> None:
    entry = await mount(options=_options(first), stored={"host": "127.0.0.1"})
    core = await _cores_own_options_step(
        hass, flow_client, hass_admin_user, entry.entry_id
    )

    resp = await tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="options"
    )

    assert _without_flow_id(resp["flow_preview"]) == _without_flow_id(core)
    assert open_flow_ids(hass) == []


async def test_an_options_flow_that_aborts_at_once_is_previewed_as_its_abort(
    hass: HomeAssistant, tools: IntegrationTools, mount: Mount
) -> None:
    entry = await mount(options=_options(_not_supported))

    resp = await tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="options"
    )

    assert (resp["flow_preview"]["type"], resp["flow_preview"]["reason"]) == (
        "abort",
        "not_supported",
    )
    assert open_flow_ids(hass) == []


async def test_a_preview_home_assistant_refuses_to_start_keeps_the_entry_read(
    hass: HomeAssistant, tools: IntegrationTools, mount: Mount
) -> None:
    """The entry has no reconfigure flow: Home Assistant's refusal comes back
    as a warning beside the entry, not instead of it."""
    entry = await mount(options=_options(_form(_HOST)))

    resp = await tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="reconfigure"
    )

    assert resp["entry"]["entry_id"] == entry.entry_id
    assert "flow_preview" not in resp
    assert any("flow_preview not read" in w for w in resp["warnings"])
    assert open_flow_ids(hass) == []


async def test_a_subentry_preview_names_its_type_and_leaves_no_flow_open(
    hass: HomeAssistant, tools: IntegrationTools, mount: Mount
) -> None:
    entry = await mount(subentries={"device": _subentry(_host_form)})

    resp = await tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="subentry", subentry_type="device"
    )

    step = resp["flow_preview"]
    fields = step.get("fields", step.get("data_schema"))
    assert [f["name"] for f in fields] == ["host"]
    assert open_flow_ids(hass) == []


async def test_a_subentry_preview_without_a_subentry_type_is_refused(
    hass: HomeAssistant, tools: IntegrationTools, mount: Mount
) -> None:
    entry = await mount(subentries={"device": _subentry(_host_form)})

    body = await rejected_call_body(
        tools.ha_get_integration(entry_id=entry.entry_id, include_flow="subentry")
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "subentry_type" in body["error"]["message"]
    assert open_flow_ids(hass) == []


async def test_subentry_parameters_without_a_subentry_preview_are_named_ignored(
    hass: HomeAssistant, tools: IntegrationTools, mount: Mount
) -> None:
    entry = await mount(subentries={"device": _subentry(_host_form)})

    resp = await tools.ha_get_integration(
        entry_id=entry.entry_id, subentry_type="device"
    )

    assert "flow_preview" not in resp
    assert any("include_flow='subentry'" in w for w in resp["warnings"])
    assert open_flow_ids(hass) == []


async def test_list_mode_include_flow_is_named_ignored_and_starts_no_flow(
    hass: HomeAssistant, tools: IntegrationTools, mount: Mount
) -> None:
    await mount(options=_options(_form(_HOST)))

    resp = await tools.ha_get_integration(include_flow="options")

    assert any("include_flow" in w for w in resp["warnings"])
    assert open_flow_ids(hass) == []


# --- the entry's options beside the preview -------------------------------------


@pytest.mark.parametrize("flow_client", ["without_component"], indirect=True)
async def test_without_the_component_options_are_read_from_the_previewed_form(
    tools: IntegrationTools, mount: Mount
) -> None:
    entry = await mount(options=_options(_form(_HOST)), stored={"host": "127.0.0.1"})

    resp = await tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="options"
    )

    assert resp["entry"]["options"] == {"host": "127.0.0.1"}


@pytest.mark.parametrize("flow_client", ["without_component"], indirect=True)
async def test_without_the_component_options_behind_a_menu_are_reported_unread(
    tools: IntegrationTools, mount: Mount
) -> None:
    """The branch forms behind a menu are not the entry's options."""
    entry = await mount(options=_options(_menu), stored={"host": "127.0.0.1"})

    resp = await tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="options"
    )

    assert "options" not in resp["entry"]
    assert any("opens with a 'menu' step" in w for w in resp["warnings"])


async def test_redact_secrets_redacts_only_the_password_option_the_preview_marks(
    redact_on: None, component_tools: IntegrationTools, mount: Mount
) -> None:
    entry = await mount(
        options=_options(_form(_SECRET)),
        stored={"host": "127.0.0.1", "api_key": "sk-LIVE"},
    )

    resp = await component_tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="options"
    )

    assert resp["entry"]["options"] == {"host": "127.0.0.1", "api_key": REDACTED_SET}
    assert "sk-LIVE" not in json.dumps(resp)


@pytest.mark.parametrize("flow_client", ["without_component"], indirect=True)
async def test_without_the_component_a_redacted_option_is_not_learned_as_a_secret(
    redact_on: None, tools: IntegrationTools, mount: Mount
) -> None:
    """The previewed form already carries the set/empty sentinel; reading the
    options from it must not register the sentinel as a secret, or every
    later response loses the set/empty distinction."""
    entry = await mount(
        options=_options(_form(_SECRET)),
        stored={"host": "127.0.0.1", "api_key": "sk-LIVE"},
    )

    resp = await tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="options"
    )

    assert resp["entry"]["options"]["api_key"] == REDACTED_SET
    assert REDACTED_SET not in known_secret_values()


async def test_redact_secrets_withholds_every_option_when_the_preview_is_no_form(
    redact_on: None, component_tools: IntegrationTools, mount: Mount
) -> None:
    """Without a form the password fields cannot be told apart."""
    entry = await mount(
        options=_options(_menu), stored={"host": "127.0.0.1", "api_key": "sk-LIVE"}
    )

    resp = await component_tools.ha_get_integration(
        entry_id=entry.entry_id, include_flow="options"
    )

    assert resp["entry"]["options"] == {"host": REDACTED_SET, "api_key": REDACTED_SET}
    assert any("no options form readable" in w for w in resp["warnings"])


# --- smart_search's options probe without the component -------------------------


@pytest.mark.parametrize("flow_client", ["without_component"], indirect=True)
async def test_the_options_probe_closes_a_flow_core_already_closed_quietly(
    core_client: HomeAssistantClient,
    mount: Mount,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A flow that aborts at once is gone: Core answers its abort with 404."""
    entry = await mount(options=_options(_not_supported))

    with (
        caplog.at_level("DEBUG", logger=_INTROSPECT_LOG),
        patch.object(
            core_client,
            "abort_options_flow",
            wraps=core_client.abort_options_flow,
        ) as aborted,
    ):
        assert await fetch_entry_options_with_status(core_client, entry.entry_id) == (
            {},
            False,
        )

    aborted.assert_awaited_once()
    assert [
        r.levelname
        for r in caplog.records
        if r.name == _INTROSPECT_LOG and "abort" in r.getMessage()
    ] == ["DEBUG"]


@pytest.mark.parametrize("flow_client", ["without_component"], indirect=True)
async def test_the_options_probe_keeps_its_read_when_the_abort_gets_no_answer(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    mount: Mount,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = await mount(options=_options(_form(_HOST)), stored={"host": "127.0.0.1"})

    with (
        caplog.at_level("DEBUG", logger=_INTROSPECT_LOG),
        _unanswered(core_client, "abort_options_flow") as aborted,
    ):
        read = await fetch_entry_options_with_status(core_client, entry.entry_id)

    (flow_id,) = open_flow_ids(hass)
    aborted.assert_awaited_once_with(flow_id)
    assert read == ({"host": "127.0.0.1"}, True)
