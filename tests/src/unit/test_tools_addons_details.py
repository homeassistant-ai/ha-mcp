"""``ha_get_app(slug=..., include=[...])``: what the component reads beside
an app's ``info``.

The component asks Supervisor through Core's own Supervisor client
(``ha_mcp_tools/app_details``); the stand-in Supervisor
(``_tools_addons_core.py``) answers it.
"""

from __future__ import annotations

from aiohasupervisor.models.addons import AddonsConfigValidate

from ._tool_errors import rejected_call_body
from ._tools_addons_core import SLUG, Route, read
from ._tools_addons_core import component_route as component_route
from ._tools_addons_core import core_route as core_route
from ._tools_addons_core import core_supervisor as core_supervisor
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app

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


async def test_a_changelog_supervisor_does_not_list_is_not_asked_for(
    component_route: Route,
) -> None:
    """Supervisor answers a missing changelog with a 200 and its own "not
    found" text, which must not reach the agent as the changelog."""
    sup = component_route.supervisor
    sup.running(changelog=False)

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
