"""``ha_get_app(slug=..., include=[...])``: what the component reads beside
an app's ``info``.

The component asks Supervisor through Core's own Supervisor client
(``ha_mcp_tools/app_details``); the stand-in Supervisor
(``_tools_addons_core.py``) answers it.
"""

from __future__ import annotations

import asyncio

import pytest
import voluptuous as vol
from aiohasupervisor.models.addons import AddonsConfigValidate, StoreAddonComplete
from voluptuous.humanize import humanize_error

from ha_mcp.config import get_global_settings

from .._redaction_registry import clean_registry as clean_registry
from .._tool_errors import rejected_call_body
from .._tools_addons_core import SLUG, Route, app_info, read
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


async def test_a_store_app_supervisor_says_nothing_about_gets_no_changelog(
    component_route: Route,
) -> None:
    """Supervisor's info on an app that is not installed has no ``changelog``
    flag, and its store answers a missing changelog with a 200 and its own
    "not found" text."""
    sup = component_route.supervisor
    info = StoreAddonComplete.from_dict(app_info(SLUG) | {"installed": False})
    sup.answer("GET", f"/addons/{SLUG}/info", info.to_dict())

    result = await read(component_route.client, slug=SLUG, include=["changelog"])

    assert "changelog" not in result
    assert ("GET", CHANGELOG) not in sup.requests
    assert result["warnings"]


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
        valid=False, message="Missing option 'port'", pwned=False
    )
    sup.answer("POST", VALIDATE, verdict.to_dict())

    result = await read(component_route.client, slug=SLUG, include=["options_check"])

    assert result["options_check"] == verdict.to_dict()
    # No candidate is sent: Supervisor then checks what it has saved.
    assert sup.sent("POST", VALIDATE) == [{}]


@pytest.mark.usefixtures("clean_registry")
@pytest.mark.parametrize(
    "password",
    [
        pytest.param("x7q", id="too-short-for-the-known-value-scrub"),
        pytest.param("k9" * 300, id="long-enough-to-be-cut-in-the-message"),
    ],
)
async def test_a_saved_password_does_not_leak_through_the_options_check(
    component_route: Route, monkeypatch: pytest.MonkeyPatch, password: str
) -> None:
    """Supervisor's verdict quotes the value that fails the schema, whole or
    cut to a prefix; neither may reach the agent."""
    monkeypatch.setattr(get_global_settings(), "redact_secrets", True)
    saved = {"pin": password}
    sup = component_route.supervisor
    sup.running(
        options=saved,
        schema=[
            {"name": "pin", "required": True, "type": "string", "format": "password"}
        ],
    )
    # The message Supervisor builds for a saved value its schema refuses.
    try:
        vol.Schema({"pin": vol.All(str, vol.Length(min=8, max=20))})(saved)
    except vol.Invalid as exc:
        message = humanize_error(saved, exc)
    sup.answer(
        "POST",
        VALIDATE,
        AddonsConfigValidate(valid=False, message=message, pwned=False).to_dict(),
    )

    result = await read(component_route.client, slug=SLUG, include=["options_check"])

    shown = result["options_check"]["message"]
    assert result["options_check"]["valid"] is False
    assert password[:3] not in shown
    assert "pin" in shown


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
    component_route: Route,
) -> None:
    """``slug="self"`` names the calling app to Supervisor's ``/addons`` API;
    its store routes know the app only by its own slug."""
    sup = component_route.supervisor
    sup.answer("GET", "/addons/self/info", app_info(SLUG, changelog=True))
    sup.reply("GET", CHANGELOG, text="## 2.0")

    result = await read(component_route.client, slug="self", include=["changelog"])

    assert result["changelog"] == "## 2.0"


async def test_a_repeated_part_is_read_once(component_route: Route) -> None:
    sup = component_route.supervisor
    sup.running(changelog=True)
    sup.reply("GET", CHANGELOG, text="## 2.0")

    result = await read(
        component_route.client, slug=SLUG, include=["changelog", "changelog"]
    )

    assert result["changelog"] == "## 2.0"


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
    assert result["warnings"]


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
