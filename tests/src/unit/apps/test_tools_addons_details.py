"""``ha_get_app(slug=..., include=[...])``: what the component reads beside
an app's ``info``.

The component asks Supervisor through Core's own Supervisor client
(``ha_mcp_tools/app_details``); the stand-in Supervisor
(``_tools_addons_core.py``) answers it.
"""

from __future__ import annotations

import asyncio

import pytest
from aiohasupervisor.models.addons import AddonsConfigValidate, StoreAddonComplete

from ha_mcp.config import get_global_settings
from ha_mcp.redaction import REDACTED_OPTIONS, REDACTED_SET

from .._redaction_registry import clean_registry as clean_registry
from .._tool_errors import rejected_call_body
from .._tools_addons_core import (
    SLUG,
    TEXT_LIMIT,
    TRUNCATED,
    Route,
    app_info,
    options_refusal,
    read,
)
from .._tools_addons_core import bridge_route as bridge_route
from .._tools_addons_core import component_route as component_route
from .._tools_addons_core import core_route as core_route
from .._tools_addons_core import core_supervisor as core_supervisor
from .._tools_addons_core import supervisor as supervisor
from .._tools_addons_core import target_app as target_app

CHANGELOG = f"/store/addons/{SLUG}/changelog"
DOCUMENTATION = f"/store/addons/{SLUG}/documentation"
AVAILABILITY = f"/store/addons/{SLUG}/availability"
VALIDATE = f"/addons/{SLUG}/options/validate"


async def test_the_changelog_and_documentation_come_as_supervisor_serves_them(
    component_route: Route,
) -> None:
    sup = component_route.supervisor
    sup.running(changelog=True, documentation=True)
    sup.reply("GET", CHANGELOG, text="## 2.0\n- New broker")
    sup.reply("GET", DOCUMENTATION, text="# Setup\nPick a port.")

    result = await read(
        component_route.client, slug=SLUG, include=["changelog", "documentation"]
    )

    assert result["changelog"] == "## 2.0\n- New broker"
    assert result["documentation"] == "# Setup\nPick a port."
    assert "warnings" not in result


async def test_a_store_apps_changelog_is_supervisors_answer(
    component_route: Route,
) -> None:
    """Supervisor's info on an app that is not installed has no ``changelog``
    flag, so only its answer says whether there is one."""
    sup = component_route.supervisor
    info = StoreAddonComplete.from_dict(app_info(SLUG) | {"installed": False})
    sup.answer("GET", f"/addons/{SLUG}/info", info.to_dict())
    sup.reply("GET", CHANGELOG, text="## 2.0\n- New broker")

    result = await read(component_route.client, slug=SLUG, include=["changelog"])

    assert result["changelog"] == "## 2.0\n- New broker"
    assert "warnings" not in result


async def test_a_missing_changelog_is_told_in_supervisors_words(
    component_route: Route,
) -> None:
    sup = component_route.supervisor
    sup.running(changelog=False)
    missing = f"No changelog found for app {SLUG}!"
    sup.reply("GET", CHANGELOG, text=missing)

    result = await read(component_route.client, slug=SLUG, include=["changelog"])

    assert result["changelog"] == missing
    assert "warnings" not in result


async def test_a_long_changelog_is_cut(component_route: Route) -> None:
    sup = component_route.supervisor
    sup.running(changelog=True)
    sup.reply("GET", CHANGELOG, text="x" * (TEXT_LIMIT + 1))

    result = await read(component_route.client, slug=SLUG, include=["changelog"])

    assert TRUNCATED in result["changelog"]
    assert result["changelog"].count("x") < TEXT_LIMIT


async def test_an_app_that_cannot_be_installed_says_why(
    component_route: Route,
) -> None:
    sup = component_route.supervisor
    sup.running()
    sup.refuse(
        "GET",
        AVAILABILITY,
        "App is not supported on aarch64",
        error_key="addon_not_supported_architecture_error",
    )

    result = await read(component_route.client, slug=SLUG, include=["availability"])

    assert result["availability"]["available"] is False
    assert "aarch64" in result["availability"]["reason"]
    assert (
        result["availability"]["error_key"] == "addon_not_supported_architecture_error"
    )


async def test_the_options_check_is_supervisors_verdict_on_the_saved_options(
    component_route: Route,
) -> None:
    sup = component_route.supervisor
    sup.running()
    verdict = AddonsConfigValidate(
        valid=False,
        message=options_refusal({"name": "x"}, "Missing option 'port'"),
        pwned=False,
    )
    sup.answer("POST", VALIDATE, verdict.to_dict())

    result = await read(component_route.client, slug=SLUG, include=["options_check"])

    assert result["options_check"] == verdict.to_dict()
    # No candidate is sent: Supervisor then checks what it has saved.
    assert sup.sent("POST", VALIDATE) == [{}]


@pytest.mark.usefixtures("redact_on")
async def test_a_saved_secret_does_not_leak_through_the_options_check(
    component_route: Route,
) -> None:
    """The message cuts this one off, so no whole value is left to search for."""
    options = {"port": 1883, "pin": "k9" * 300}
    problem = f"Missing option 'host' in root in Target ({SLUG})"
    sup = component_route.supervisor
    sup.running(
        options=options,
        schema=[
            {"name": "port", "required": True, "type": "integer"},
            {"name": "pin", "required": True, "type": "string", "format": "password"},
        ],
    )
    message = options_refusal(options, problem)
    sup.answer(
        "POST",
        VALIDATE,
        AddonsConfigValidate(valid=False, message=message, pwned=False).to_dict(),
    )

    result = await read(component_route.client, slug=SLUG, include=["options_check"])

    shown = result["options_check"]["message"]
    assert shown == f"{problem}. Got {REDACTED_OPTIONS}"


@pytest.mark.usefixtures("redact_on")
async def test_a_refused_options_check_is_only_supervisors_refusal(
    component_route: Route,
) -> None:
    sup = component_route.supervisor
    sup.running()
    sup.refuse("POST", VALIDATE, "App is not installed")

    result = await read(component_route.client, slug=SLUG, include=["options_check"])

    assert result["options_check"] == {
        "error": "App is not installed",
        "error_key": None,
    }


async def test_parts_are_read_side_by_side(component_route: Route) -> None:
    """One slow part must not hold back the others: read in turn, four slow
    parts together outlast the server's wait for the component's reply."""
    sup = component_route.supervisor
    sup.running(changelog=True, documentation=True)
    # The changelog is answered only once the documentation is asked for too,
    # which never happens while the parts are read one after another.
    sup.reply("GET", CHANGELOG, text="## 2.0", after=("GET", DOCUMENTATION))
    sup.reply("GET", DOCUMENTATION, text="# Setup")

    async with asyncio.timeout(5):
        result = await read(
            component_route.client, slug=SLUG, include=["changelog", "documentation"]
        )

    assert result["changelog"] == "## 2.0"
    assert result["documentation"] == "# Setup"


async def test_an_empty_include_without_a_slug_is_refused(core_route: Route) -> None:
    body = await rejected_call_body(read(core_route.client, include=[]))

    assert body["parameter"] == "include"


async def test_details_of_self_are_read_for_the_app_itself(
    bridge_route: Route,
) -> None:
    """``self`` names the app HA-MCP runs in only to a request that app makes;
    the component asks from Core, for which no Supervisor route knows it."""
    sup = bridge_route.supervisor
    sup.answer("GET", "/addons/self/info", app_info(SLUG))
    verdict = AddonsConfigValidate(valid=True, message="", pwned=False).to_dict()
    sup.answer("POST", VALIDATE, verdict)

    result = await read(bridge_route.client, slug="self", include=["options_check"])

    assert result["options_check"] == verdict


async def test_a_secret_listed_for_one_app_is_hidden_when_read_as_self(
    bridge_route: Route, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_global_settings()
    monkeypatch.setattr(settings, "redact_secrets", True)
    monkeypatch.setattr(settings, "redact_app_option_keys", f"{SLUG}:secret_path")
    options = {"secret_path": "/private_path"}
    sup = bridge_route.supervisor
    schema = [{"name": "secret_path", "optional": True, "type": "string"}]
    info = app_info(SLUG, options=options, schema=schema)
    sup.answer("GET", "/addons/self/info", info)

    result = await read(bridge_route.client, slug="self")

    assert result["addon"]["options"] == {"secret_path": REDACTED_SET}


async def test_a_repeated_part_is_read_once(component_route: Route) -> None:
    sup = component_route.supervisor
    sup.running(changelog=True)
    sup.reply("GET", CHANGELOG, text="## 2.0")

    result = await read(
        component_route.client, slug=SLUG, include=["changelog", "changelog"]
    )

    assert result["changelog"] == "## 2.0"
    assert sup.requests.count(("GET", CHANGELOG)) == 1


async def test_a_refused_part_keeps_supervisors_error_key(
    component_route: Route,
) -> None:
    sup = component_route.supervisor
    sup.running(changelog=True)
    sup.refuse(
        "GET", CHANGELOG, "System is not ready", error_key="system_not_ready_error"
    )

    result = await read(component_route.client, slug=SLUG, include=["changelog"])

    assert result["changelog"]["error_key"] == "system_not_ready_error"
    [warning] = result["warnings"]
    assert "System is not ready" in warning


async def test_without_the_component_the_details_say_what_needs_it(
    core_route: Route,
) -> None:
    core_route.supervisor.running(changelog=True)

    result = await read(core_route.client, slug=SLUG, include=["changelog"])

    assert result["addon"]["slug"] == SLUG
    assert "changelog" not in result
    assert any("component" in warning for warning in result["warnings"])


async def test_include_without_a_slug_is_refused(core_route: Route) -> None:
    body = await rejected_call_body(read(core_route.client, include=["changelog"]))

    assert body["parameter"] == "include"
