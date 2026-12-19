"""``ha_manage_app``'s lifecycle, store-wide and store-repository modes.

Each test runs the tool against the stand-in Supervisor
(``_tools_addons_core.py``) and checks what Supervisor was asked and what the
tool reports: lifecycle actions and the app's refusal to update itself,
``check_updates``'s store diff, the idempotent repository actions, and the
parameters each mode refuses so a call has one meaning.
"""

from __future__ import annotations

from typing import Any

import pytest
from aiohasupervisor.models import AddonStage, AddonState, StoreInfo
from aiohasupervisor.models.addons import CpuArch, Repository, StoreAddon

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings
from ha_mcp.redaction import known_secret_values

from .._haos_build_core import supervisor_info
from .._supervisor_logs_core import route as route
from .._tool_errors import rejected_call_body
from .._tools_addons_core import SLUG, Route, app_info, manage, read
from .._tools_addons_core import app_route as app_route
from .._tools_addons_core import core_route as core_route
from .._tools_addons_core import core_supervisor as core_supervisor
from .._tools_addons_core import fresh_secrets as fresh_secrets
from .._tools_addons_core import supervisor as supervisor
from .._tools_addons_core import target_app as target_app

REPO_URL = "https://github.com/example/home-assistant-apps"
CORE_APPS_URL = "https://github.com/home-assistant/apps"
# The url Supervisor serves for its built-in "core" repository (store/built-in.json).
CORE_REPOSITORY_URL = "https://home-assistant.io/addons"
REPOSITORIES = "/store/repositories"
REGISTRIES = "/docker/registries"
LOGIN = {"username": "builder", "password": "registry-login-password"}


def _app(slug: str, version: str, *, update_available: bool = False) -> StoreAddon:
    """A ``/store`` entry: ``version_latest`` is what installing would get;
    ``version`` is the installed one, None for an app not installed."""
    return StoreAddon(
        advanced=False,
        available=True,
        build=False,
        description="An app in the store",
        homeassistant=None,
        icon=False,
        logo=False,
        name=slug.replace("_", " ").title(),
        repository="core",
        slug=slug,
        stage=AddonStage.STABLE,
        update_available=update_available,
        url=None,
        version_latest=version,
        version=None,
        arch=[CpuArch.AMD64],
        documentation=False,
        installed=False,
    )


def _store(*apps: StoreAddon) -> dict[str, Any]:
    """``GET /store`` as Supervisor answers it, built from its model."""
    return StoreInfo(repositories=[], addons=list(apps)).to_dict()


# The store a Supervisor install serves with only the official repository.
_OFFICIAL_STORE = StoreInfo(
    repositories=[
        Repository(
            slug="core",
            name="Official apps",
            source="core",
            url=CORE_REPOSITORY_URL,
            maintainer="Home Assistant",
        )
    ],
    addons=[],
).to_dict()


class TestOwnAndProxyAppSettings:
    @pytest.mark.parametrize("slug", [SLUG, "self"])
    async def test_running_server_settings_stay_under_operator_control(
        self, app_route: Route, slug: str
    ) -> None:
        app_route.supervisor.answer("GET", "/addons/self/info", app_info(SLUG))
        denied = await rejected_call_body(
            manage(app_route.client, slug=slug, configuration={"watchdog": True})
        )
        assert "Apps UI" in denied["error"]["suggestion"]
        assert app_route.supervisor.requests == [("GET", "/addons/self/info")]

    @pytest.mark.parametrize(
        "slug", ["local_ha_mcp_webhook_proxy", "local_ha_mcp_webhook_proxy_dev"]
    )
    async def test_webhook_proxy_settings_can_be_changed(
        self, route: Route, slug: str
    ) -> None:
        endpoint = f"/addons/{slug}/options"
        route.supervisor.answer("POST", endpoint, {})
        await manage(route.client, slug=slug, configuration={"watchdog": True})
        assert route.supervisor.sent("POST", endpoint) == [{"watchdog": True}]


class TestLifecycleActions:
    @pytest.mark.parametrize(
        ("action", "settings", "endpoint"),
        [
            ("update", {"backup": True}, f"/store/addons/{SLUG}/update"),
            ("uninstall", {"remove_config": True}, f"/addons/{SLUG}/uninstall"),
            ("rebuild", {"force": True}, f"/addons/{SLUG}/rebuild"),
        ],
    )
    async def test_lifecycle_options_reach_the_native_action(
        self, core_route: Route, action: str, settings: dict, endpoint: str
    ) -> None:
        core_route.supervisor.answer("POST", endpoint, {})
        await manage(
            core_route.client, slug=SLUG, action=action, action_options=settings
        )
        assert core_route.supervisor.sent("POST", endpoint) == [settings]

    async def test_install_posts_to_the_store_with_a_json_body(
        self, route: Route
    ) -> None:
        """Supervisor's install handler parses an optional JSON body."""
        install = f"/store/addons/{SLUG}/install"
        route.supervisor.answer("POST", install, {})

        result = await manage(route.client, slug=SLUG, action="install")

        assert (result["action"], result["slug"]) == ("install", SLUG)
        assert route.supervisor.sent("POST", install) == [{}]

    @pytest.mark.parametrize(
        ("action", "state", "warned"),
        [("start", AddonState.STARTED, False), ("restart", AddonState.ERROR, True)],
    )
    async def test_a_start_reports_the_state_supervisor_gives_right_after(
        self, core_route: Route, action: str, state: AddonState, warned: bool
    ) -> None:
        """Supervisor accepts a start of an app that exits at startup."""
        core_route.supervisor.answer("POST", f"/addons/{SLUG}/{action}", {})
        core_route.supervisor.running(state=state)

        result = await manage(core_route.client, slug=SLUG, action=action)

        assert (result["action"], result["state"]) == (action, state.value)
        assert ("warnings" in result) is warned
        if warned:
            assert state.value in result["warnings"][0]
        assert core_route.supervisor.requests == [
            ("POST", f"/addons/{SLUG}/{action}"),
            ("GET", f"/addons/{SLUG}/info"),
        ]

    async def test_a_start_whose_state_cannot_be_read_back_still_succeeded(
        self, core_route: Route
    ) -> None:
        """Supervisor already started the app, so a failed read must not look
        like a failed start an agent would repeat."""
        refusal = "App info is not available right now"
        core_route.supervisor.answer("POST", f"/addons/{SLUG}/start", {})
        core_route.supervisor.refuse("GET", f"/addons/{SLUG}/info", refusal)

        result = await manage(core_route.client, slug=SLUG, action="start")

        assert result["success"] is True
        assert "state" not in result
        [warning] = result["warnings"]
        assert refusal in warning

    async def test_inside_the_app_updating_itself_gets_supervisors_refusal_and_guidance(
        self, app_route: Route
    ) -> None:
        """Supervisor refuses an app updating itself; the update entity can."""
        update = f"/store/addons/{SLUG}/update"
        app_route.supervisor.refuse(
            "POST", update, f"App {SLUG} can't update itself!", status=403
        )

        body = await rejected_call_body(
            manage(app_route.client, slug=SLUG, action="update")
        )

        assert "can't update itself" in body["error"]["message"]
        assert "ha_manage_updates" in body["error"]["suggestions"][0]
        assert app_route.supervisor.requests == [("POST", update)]

    @pytest.mark.parametrize("action", ["stop", "restart", "rebuild", "uninstall"])
    async def test_inside_the_app_stopping_itself_is_refused_as_a_policy(
        self, app_route: Route, action: str
    ) -> None:
        """Supervisor allows it, but the call would end the server answering it."""
        app_route.supervisor.answer("GET", "/addons/self/info", app_info(SLUG))

        body = await rejected_call_body(
            manage(app_route.client, slug="self", action=action)
        )

        assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
        assert body["self_slug"] == SLUG
        assert "Apps UI" in body["error"]["suggestion"]
        assert app_route.supervisor.requests == [("GET", "/addons/self/info")]

    async def test_inside_the_app_a_missing_identity_refuses_rather_than_guesses(
        self, app_route: Route
    ) -> None:
        app_route.supervisor.answer("GET", "/addons/self/info", None)

        body = await rejected_call_body(
            manage(app_route.client, slug="core_ssh", action="stop")
        )

        assert "no app identity" in body["error"]["message"]
        assert app_route.supervisor.requests == [("GET", "/addons/self/info")]

    async def test_inside_the_app_stopping_another_app_goes_ahead(
        self, app_route: Route
    ) -> None:
        stop = "/addons/core_ssh/stop"
        app_route.supervisor.answer("GET", "/addons/self/info", app_info(SLUG))
        app_route.supervisor.answer("POST", stop, {})

        result = await manage(app_route.client, slug="core_ssh", action="stop")

        assert result["success"] is True
        assert app_route.supervisor.requests == [
            ("GET", "/addons/self/info"),
            ("POST", stop),
        ]

    async def test_outside_the_app_an_update_asks_for_no_identity(
        self, core_route: Route
    ) -> None:
        update = "/store/addons/core_ssh/update"
        core_route.supervisor.answer("POST", update, {})

        await manage(core_route.client, slug="core_ssh", action="update")

        assert core_route.supervisor.requests == [("POST", update)]

    async def test_an_unknown_action_is_rejected(
        self, unreachable_client: HomeAssistantClient
    ) -> None:
        body = await rejected_call_body(
            manage(unreachable_client, slug=SLUG, action="frobnicate")
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"

    @pytest.mark.parametrize(
        ("call", "parameter"),
        [
            ({"slug": ".."}, "slug"),
            ({"slug": "../../host/reboot?", "action": "start"}, "slug"),
            ({"action": "remove_repository", "repository": "core%2Fssh"}, "repository"),
        ],
        ids=["ha_get_app", "lifecycle", "remove-repository"],
    )
    async def test_a_slug_that_could_leave_its_path_never_reaches_supervisor(
        self, core_route: Route, call: dict[str, Any], parameter: str
    ) -> None:
        tool = read if call.keys() == {"slug"} else manage

        body = await rejected_call_body(tool(core_route.client, **call))

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert body["parameter"] == parameter
        assert core_route.supervisor.requests == []

    @pytest.mark.parametrize(
        ("parameter", "value", "named"),
        [
            ("path", "/info", "path"),
            ("options", {"k": "v"}, "config parameters"),
            ("array_patch", {"operations": []}, "array_patch"),
            ("method", "POST", "method"),
            ("body", {"probe": True}, "body"),
            ("debug", True, "debug"),
            ("port", 8123, "port"),
            ("offset", 1, "offset"),
            ("limit", 1, "limit"),
            ("websocket", True, "websocket"),
            ("wait_for_close", False, "wait_for_close"),
            ("message_limit", 1, "message_limit"),
            ("message_offset", 1, "message_offset"),
            ("summarize", True, "summarize"),
            ("python_transform", "response = response", "python_transform"),
            ("request_headers", {"X-Test": "value"}, "request_headers"),
            ("subprotocols", ["tty"], "subprotocols"),
            ("send_messages", ["ls"], "send_messages"),
            ("timeout", 5, "timeout"),
            ("body_base64", "YQ==", "body_base64"),
        ],
    )
    async def test_a_lifecycle_action_refuses_another_modes_parameter(
        self,
        unreachable_client: HomeAssistantClient,
        parameter: str,
        value: Any,
        named: str,
    ) -> None:
        body = await rejected_call_body(
            manage(unreachable_client, slug=SLUG, action="start", **{parameter: value})
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert named in body["error"]["message"]


class TestStdin:
    STDIN = f"/addons/{SLUG}/stdin"

    @pytest.mark.parametrize("given", [{"command": "restart"}, "hello"])
    async def test_the_input_reaches_the_app_through_cores_service(
        self, core_route: Route, given: dict[str, str] | str
    ) -> None:
        """Core JSON-encodes it, a string included."""
        core_route.supervisor.answer("POST", self.STDIN, {})

        result = await manage(
            core_route.client,
            slug=SLUG,
            action="stdin",
            action_options={"input": given},
        )

        assert (result["action"], result["slug"]) == ("stdin", SLUG)
        assert core_route.supervisor.sent("POST", self.STDIN) == [given]

    async def test_the_app_named_by_slug_is_the_one_written_to(
        self, core_route: Route
    ) -> None:
        """An ``app`` in the payload must not redirect the write while the
        result names the slug."""
        core_route.supervisor.answer("POST", self.STDIN, {})

        await manage(
            core_route.client,
            slug=SLUG,
            action="stdin",
            action_options={"app": "core_other", "input": "x"},
        )

        assert core_route.supervisor.requests == [("POST", self.STDIN)]

    async def test_a_refusal_carries_its_reason(self, core_route: Route) -> None:
        core_route.supervisor.refuse(
            "POST", self.STDIN, f"App {SLUG} does not support writing to stdin!"
        )

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                action="stdin",
                action_options={"input": "x"},
            )
        )

        assert "does not support writing to stdin" in body["error"]["message"]

    @pytest.mark.parametrize(
        ("options", "named"), [(None, "input"), ({"input": "x", "extra": 1}, "extra")]
    )
    async def test_cores_verdict_on_the_payload_reaches_the_caller(
        self, core_route: Route, options: dict[str, Any] | None, named: str
    ) -> None:
        """Core's action schema judges the payload; nothing reaches the app."""
        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, action="stdin", action_options=options)
        )

        assert named in body["error"]["message"]
        assert core_route.supervisor.requests == []


class TestCheckUpdates:
    """``check_updates`` reloads the store and reports what the reload changed."""

    async def test_it_reloads_the_store(self, core_route: Route) -> None:
        core_route.supervisor.answer("GET", "/store", _store())
        core_route.supervisor.answer("POST", "/store/reload", {})

        result = await manage(core_route.client, action="check_updates")

        assert result["action"] == "check_updates"
        assert core_route.supervisor.requests == [
            ("GET", "/store"),
            ("POST", "/store/reload"),
            ("GET", "/store"),
        ]

    async def test_it_names_the_versions_the_reload_discovered(
        self, core_route: Route
    ) -> None:
        sup = core_route.supervisor
        sup.answer(
            "GET", "/store", _store(_app("local_thing", "1.0.1"), _app("b", "6"))
        )
        sup.answer(
            "GET",
            "/store",
            _store(_app("local_thing", "1.0.3"), _app("b", "6"), _app("new_app", "1")),
        )
        sup.answer("POST", "/store/reload", {})

        result = await manage(core_route.client, action="check_updates")

        changed = {entry["slug"]: entry for entry in result["changed"]}
        assert set(changed) == {"local_thing", "new_app"}
        assert changed["local_thing"]["version_before"] == "1.0.1"
        assert changed["local_thing"]["version_after"] == "1.0.3"
        assert changed["new_app"]["version_before"] is None

    async def test_it_reports_an_app_that_left_the_store(
        self, core_route: Route
    ) -> None:
        """A removed or unreachable repository takes its apps with it."""
        sup = core_route.supervisor
        sup.answer("GET", "/store", _store(_app("kept", "6"), _app("gone_app", "1")))
        sup.answer("GET", "/store", _store(_app("kept", "6")))
        sup.answer("POST", "/store/reload", {})

        result = await manage(core_route.client, action="check_updates")

        assert result["changed"] == [
            {
                "slug": "gone_app",
                "name": "Gone App",
                "version_before": "1",
                "version_after": None,
            }
        ]

    async def test_it_lists_the_apps_with_an_update_and_installs_nothing(
        self, core_route: Route
    ) -> None:
        sup = core_route.supervisor
        sup.answer("GET", "/store", _store())
        sup.answer(
            "GET",
            "/store",
            _store(
                _app("core_mosquitto", "6.5.2", update_available=True), _app("b", "1")
            ),
        )
        sup.answer("POST", "/store/reload", {})

        result = await manage(core_route.client, action="check_updates")

        assert [entry["slug"] for entry in result["updates_available"]] == [
            "core_mosquitto"
        ]
        assert "action='update'" in result["message"]

    async def test_an_unreadable_store_costs_detail_not_the_reload(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.refuse("GET", "/store", "store unavailable")
        core_route.supervisor.answer("POST", "/store/reload", {})

        result = await manage(core_route.client, action="check_updates")

        assert result["success"] is True
        # Null, not []: "0 changed" would claim the store was read.
        assert (result["changed"], result["updates_available"]) == (None, None)
        assert "unknown" in result["message"]
        assert len(result["warnings"]) == 4

    @pytest.mark.parametrize("failing", ["before", "after"])
    async def test_a_half_read_store_is_not_diffed(
        self, core_route: Route, failing: str
    ) -> None:
        """An unread side taken as empty would report every app as new or gone."""
        sup = core_route.supervisor
        read_store = {"before": [False, True], "after": [True, False]}[failing]
        for readable in read_store:
            if readable:
                sup.answer("GET", "/store", _store(_app("a", "6"), _app("b", "1")))
            else:
                sup.refuse("GET", "/store", "store unavailable")
        sup.answer("POST", "/store/reload", {})

        result = await manage(core_route.client, action="check_updates")

        assert result["changed"] is None
        assert any("could not be read" in w for w in result["warnings"])
        expected: list[Any] | None = None if failing == "after" else []
        assert result["updates_available"] == expected

    async def test_a_failed_store_read_carries_its_cause(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.refuse("GET", "/store", "Token is not valid", 401)
        core_route.supervisor.answer("GET", "/store", _store())
        core_route.supervisor.answer("POST", "/store/reload", {})

        result = await manage(core_route.client, action="check_updates")

        assert any("Token is not valid" in w for w in result["warnings"])

    async def test_a_failed_reload_stays_a_failure(self, core_route: Route) -> None:
        core_route.supervisor.answer("GET", "/store", _store())
        core_route.supervisor.refuse("POST", "/store/reload", "connection refused")
        core_route.supervisor.answer("GET", "/supervisor/info", supervisor_info())

        body = await rejected_call_body(
            manage(core_route.client, action="check_updates")
        )

        assert "connection refused" in body["error"]["message"]
        assert "pending update" not in body["error"]["message"]
        assert core_route.supervisor.requests == [
            ("GET", "/store"),
            ("POST", "/store/reload"),
            ("GET", "/supervisor/info"),
        ]

    @pytest.mark.parametrize(
        ("message", "pending"),
        [
            (
                (
                    "'StoreManager.reload' blocked from execution, supervisor needs "
                    "to be updated first"
                ),
                True,
            ),
            ("failed to update app core_mosquitto on supervisor", False),
        ],
        ids=["supervisor-update-pending", "app-update-failed"],
    )
    async def test_only_a_pending_supervisor_update_is_explained_as_one(
        self, core_route: Route, message: str, pending: bool
    ) -> None:
        core_route.supervisor.answer("GET", "/store", _store())
        core_route.supervisor.refuse("POST", "/store/reload", message)
        core_route.supervisor.answer(
            "GET", "/supervisor/info", supervisor_info(update_available=pending)
        )

        body = await rejected_call_body(
            manage(core_route.client, action="check_updates")
        )

        assert ("pending update" in body["error"]["message"]) is pending

    @pytest.mark.parametrize(
        ("overrides", "named"),
        [
            ({"slug": "core_mosquitto"}, "slug"),
            ({"repository": "0f1cc410"}, "repository"),
            ({"path": "/api/status"}, "path"),
            ({"boot": "auto"}, "config parameters"),
            ({"websocket": True}, "websocket"),
        ],
    )
    async def test_it_refuses_a_narrower_scope(
        self,
        unreachable_client: HomeAssistantClient,
        overrides: dict[str, Any],
        named: str,
    ) -> None:
        body = await rejected_call_body(
            manage(unreachable_client, action="check_updates", **overrides)
        )

        assert named in body["error"]["message"]


class TestRepositories:
    async def test_add_posts_the_trimmed_url_without_a_slug(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.answer("POST", REPOSITORIES, {})

        result = await manage(
            core_route.client, action="add_repository", repository=f"  {REPO_URL}  "
        )

        assert (result["action"], result["repository"]) == ("add_repository", REPO_URL)
        assert core_route.supervisor.sent("POST", REPOSITORIES) == [
            {"repository": REPO_URL}
        ]

    async def test_remove_deletes_by_slug_without_a_body(
        self, app_route: Route
    ) -> None:
        app_route.supervisor.answer("DELETE", f"{REPOSITORIES}/0f1cc410", {})

        result = await manage(
            app_route.client, action="remove_repository", repository="0f1cc410"
        )

        assert result["repository"] == "0f1cc410"
        assert app_route.supervisor.sent("DELETE", f"{REPOSITORIES}/0f1cc410") == [None]

    async def test_an_unknown_outcome_survives_the_repository_guidance(
        self, route: Route
    ) -> None:
        route.supervisor.drop("POST", REPOSITORIES)

        body = await rejected_call_body(
            manage(route.client, action="add_repository", repository=REPO_URL)
        )

        assert (body["outcome"], body["method"]) == ("unknown", "POST")
        assert body["endpoint"] == REPOSITORIES

    @pytest.mark.parametrize(
        ("requested", "source", "slug"),
        [(REPO_URL, REPO_URL, "abc123"), ("core", "core", "core")],
    )
    async def test_adding_a_repository_already_in_the_store_succeeds(
        self, route: Route, requested: str, source: str, slug: str
    ) -> None:
        route.supervisor.refuse(
            "POST", REPOSITORIES, "Repository registration declined"
        )
        repository = Repository(
            slug=slug,
            name="Test apps",
            source=source,
            url=CORE_REPOSITORY_URL if source == "core" else source,
            maintainer="Test",
        )
        route.supervisor.answer(
            "GET", "/store", StoreInfo(repositories=[repository], addons=[]).to_dict()
        )

        result = await manage(
            route.client, action="add_repository", repository=requested
        )

        assert result["repository"] == requested
        assert result["success"] is True
        assert "no change needed" in result["message"]

    @pytest.mark.parametrize(
        "requested", [CORE_APPS_URL, "https://github.com/home-assistant/addons"]
    )
    async def test_a_refused_add_no_store_row_names_returns_supervisors_refusal(
        self, core_route: Route, requested: str
    ) -> None:
        """Through Core, which drops Supervisor's error key, an add is a no-op
        only when the store Supervisor serves names the repository."""
        core_route.supervisor.refuse(
            "POST", REPOSITORIES, "Repository registration declined"
        )
        core_route.supervisor.answer("GET", "/store", _OFFICIAL_STORE)

        body = await rejected_call_body(
            manage(core_route.client, action="add_repository", repository=requested)
        )

        assert body["error"]["code"] == "SERVICE_CALL_FAILED"
        assert "Repository registration declined" in body["error"]["details"]

    @pytest.mark.parametrize(
        "requested", [CORE_APPS_URL, "https://github.com/home-assistant/addons"]
    )
    async def test_an_add_supervisor_refuses_by_a_held_repositorys_name_is_a_no_op(
        self, core_route: Route, requested: str
    ) -> None:
        """Supervisor resolves an official alias to the repository it holds
        and refuses the add by that name, which the store lists."""
        core_route.supervisor.refuse(
            "POST", REPOSITORIES, "Can't add core, already in the store"
        )
        core_route.supervisor.answer("GET", "/store", _OFFICIAL_STORE)

        result = await manage(
            core_route.client, action="add_repository", repository=requested
        )

        assert result["success"] is True
        assert "already registered" in result["message"]

    async def test_direct_repository_conflict_uses_supervisors_error_key(
        self, app_route: Route
    ) -> None:
        app_route.supervisor.refuse(
            "POST",
            REPOSITORIES,
            "Repository registration declined",
            status=409,
            error_key="store_repository_already_added_error",
        )
        result = await manage(
            app_route.client, action="add_repository", repository=REPO_URL
        )
        assert "already registered" in result["message"]
        assert app_route.supervisor.requests == [("POST", REPOSITORIES)]

    async def test_removing_a_repository_not_in_the_store_succeeds(
        self, route: Route
    ) -> None:
        route.supervisor.refuse(
            "DELETE",
            f"{REPOSITORIES}/deadbeef",
            "Repository removal declined",
            404,
        )

        route.supervisor.answer("GET", "/store", _store())
        result = await manage(
            route.client, action="remove_repository", repository="deadbeef"
        )

        assert result["success"] is True
        assert "no change needed" in result["message"]

    async def test_a_not_found_about_something_else_still_fails(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.refuse(
            "DELETE", f"{REPOSITORIES}/x", "App core_foo not found"
        )
        still_listed = Repository(
            slug="x", name="Test apps", source=REPO_URL, url=REPO_URL, maintainer="Test"
        )
        core_route.supervisor.answer(
            "GET", "/store", StoreInfo(repositories=[still_listed], addons=[]).to_dict()
        )

        await rejected_call_body(
            manage(core_route.client, action="remove_repository", repository="x")
        )

    async def test_a_refused_permission_is_not_taken_for_an_existing_repository(
        self, app_route: Route
    ) -> None:
        app_route.supervisor.refuse(
            "POST",
            REPOSITORIES,
            "Denied, though the repository is already in the store",
            403,
        )

        body = await rejected_call_body(
            manage(app_route.client, action="add_repository", repository=REPO_URL)
        )

        assert body["error"]["code"] == "AUTH_INSUFFICIENT_PERMISSIONS"

    @pytest.mark.parametrize(
        ("action", "message", "advice"),
        [
            ("add_repository", "invalid repository", "app (add-on) repository URL"),
            (
                "remove_repository",
                "Can't remove repository, it is used by installed apps",
                "uninstalled",
            ),
        ],
    )
    async def test_a_failed_repository_action_gets_repository_advice(
        self, core_route: Route, action: str, message: str, advice: str
    ) -> None:
        """A refused repository action still gets repository advice when the
        store cannot be read back."""
        path = REPOSITORIES if action == "add_repository" else f"{REPOSITORIES}/abc123"
        method = "POST" if action == "add_repository" else "DELETE"
        core_route.supervisor.refuse(method, path, message)
        core_route.supervisor.refuse("GET", "/store", "store unavailable")
        repository = REPO_URL if action == "add_repository" else "abc123"

        body = await rejected_call_body(
            manage(core_route.client, action=action, repository=repository)
        )

        error = body["error"]
        # A single suggestion is given under the singular key.
        suggestions = " ".join(
            [error.get("suggestion", ""), *error.get("suggestions", [])]
        )
        assert advice in suggestions
        assert "connection" not in suggestions.lower()

    @pytest.mark.parametrize(
        ("action", "listed", "message"),
        [
            ("add_repository", "core", "invalid repository"),
            (
                "remove_repository",
                "abc123",
                "Can't remove repository, it is used by installed apps",
            ),
        ],
    )
    async def test_a_refusal_the_store_does_not_explain_still_fails(
        self, core_route: Route, action: str, listed: str, message: str
    ) -> None:
        """The store is readable and shows the refused change is not already
        in place: the add is absent from it, the removed one still listed."""
        adding = action == "add_repository"
        path = REPOSITORIES if adding else f"{REPOSITORIES}/abc123"
        core_route.supervisor.refuse("POST" if adding else "DELETE", path, message)
        stored = Repository(
            slug=listed,
            name="Test apps",
            source="core" if adding else REPO_URL,
            url=CORE_APPS_URL if adding else REPO_URL,
            maintainer="Test",
        )
        core_route.supervisor.answer(
            "GET", "/store", StoreInfo(repositories=[stored], addons=[]).to_dict()
        )

        body = await rejected_call_body(
            manage(
                core_route.client,
                action=action,
                repository=REPO_URL if adding else "abc123",
            )
        )

        assert body["error"]["code"] == "SERVICE_CALL_FAILED"
        assert message in str(body)

    @pytest.mark.parametrize("repository", [None, "   "])
    async def test_a_repository_action_needs_a_repository(
        self, unreachable_client: HomeAssistantClient, repository: str | None
    ) -> None:
        body = await rejected_call_body(
            manage(
                unreachable_client, action="remove_repository", repository=repository
            )
        )

        assert body["parameter"] == "repository"

    @pytest.mark.parametrize(
        ("parameter", "value", "named"),
        [
            ("slug", "core_ssh", "slug"),
            ("path", "/info", "path"),
            ("options", {"k": "v"}, "config parameters"),
            ("method", "POST", "method"),
        ],
    )
    async def test_a_repository_action_refuses_another_modes_parameter(
        self,
        unreachable_client: HomeAssistantClient,
        parameter: str,
        value: Any,
        named: str,
    ) -> None:
        body = await rejected_call_body(
            manage(
                unreachable_client,
                action="add_repository",
                repository=REPO_URL,
                **{parameter: value},
            )
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert named in body["error"]["message"]

    async def test_a_repository_without_a_repository_action_is_refused(
        self, unreachable_client: HomeAssistantClient
    ) -> None:
        body = await rejected_call_body(
            manage(unreachable_client, slug="core_ssh", repository=REPO_URL)
        )

        assert body["parameter"] == "repository"


class TestRegistries:
    """The Apps page's Registries tab: Supervisor's container registry logins."""

    async def test_add_posts_the_login_under_its_hostname(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.answer("POST", REGISTRIES, {})

        result = await manage(
            core_route.client,
            action="add_registry",
            registry=" ghcr.io ",
            action_options=LOGIN,
        )

        assert (result["action"], result["registry"]) == ("add_registry", "ghcr.io")
        assert core_route.supervisor.sent("POST", REGISTRIES) == [{"ghcr.io": LOGIN}]

    async def test_remove_deletes_the_hostname(self, core_route: Route) -> None:
        path = f"{REGISTRIES}/registry.example.com"
        core_route.supervisor.answer("DELETE", path, {})

        result = await manage(
            core_route.client,
            action="remove_registry",
            registry="registry.example.com",
        )

        assert result["registry"] == "registry.example.com"
        assert core_route.supervisor.requests == [("DELETE", path)]

    async def test_supervisors_refusal_reaches_the_caller(
        self, core_route: Route
    ) -> None:
        refusal = "Hostname ghcr.io does not exist in registries"
        core_route.supervisor.refuse("DELETE", f"{REGISTRIES}/ghcr.io", refusal, 404)

        body = await rejected_call_body(
            manage(core_route.client, action="remove_registry", registry="ghcr.io")
        )

        assert refusal in body["error"]["message"]

    @pytest.mark.parametrize(
        ("overrides", "parameter"),
        [
            ({"action": "add_registry", "action_options": LOGIN}, "registry"),
            ({"action": "remove_registry", "registry": " "}, "registry"),
            (
                {"action": "remove_registry", "registry": "x.io", "action_options": {}},
                "action_options",
            ),
            ({"action": "start", "slug": SLUG, "registry": "ghcr.io"}, "registry"),
            ({"action": "check_updates", "registry": "ghcr.io"}, "registry"),
            (
                {"action": "add_repository", "repository": REPO_URL, "registry": "x"},
                "registry",
            ),
        ],
        ids=[
            "add-unnamed",
            "remove-unnamed",
            "remove-with-options",
            "lifecycle-action",
            "store-action",
            "repository-action",
        ],
    )
    async def test_a_call_that_misplaces_or_omits_the_registry_is_refused(
        self, core_route: Route, overrides: dict[str, Any], parameter: str
    ) -> None:
        body = await rejected_call_body(manage(core_route.client, **overrides))

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert body["parameter"] == parameter
        assert core_route.supervisor.requests == []

    async def test_supervisor_judges_the_login(self, core_route: Route) -> None:
        """A login Supervisor refuses comes back with Supervisor's reason."""
        refusal = "required key not provided @ data['ghcr.io']['password']"
        core_route.supervisor.refuse("POST", REGISTRIES, refusal)

        body = await rejected_call_body(
            manage(core_route.client, action="add_registry", registry="ghcr.io")
        )

        assert refusal in body["error"]["message"]

    async def test_it_refuses_an_apps_slug(self, core_route: Route) -> None:
        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                action="add_registry",
                registry="ghcr.io",
                action_options=LOGIN,
            )
        )

        assert "slug" in body["error"]["message"]
        assert core_route.supervisor.requests == []

    async def test_the_password_is_kept_out_of_later_results(
        self,
        core_route: Route,
        monkeypatch: pytest.MonkeyPatch,
        fresh_secrets: None,
    ) -> None:
        """Under redact_secrets the submitted password joins the values scrubbed
        from every later response."""
        monkeypatch.setattr(get_global_settings(), "redact_secrets", True)
        core_route.supervisor.answer("POST", REGISTRIES, {})

        await manage(
            core_route.client,
            action="add_registry",
            registry="ghcr.io",
            action_options=LOGIN,
        )

        assert LOGIN["password"] in known_secret_values()
