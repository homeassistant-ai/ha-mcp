"""``ha_manage_app``'s idempotent store-repository actions.

Each test runs the tool against the stand-in Supervisor and checks what
Supervisor was asked and what the tool reports: an add or remove that leaves
the store as asked is a no-op, read back from the store Supervisor serves,
and every other refusal reaches the caller with repository advice.
"""

from __future__ import annotations

from typing import Any

import pytest
from aiohasupervisor.models import StoreInfo
from aiohasupervisor.models.addons import Repository

from ha_mcp.client.rest_client import HomeAssistantClient

from .._supervisor_logs_core import route as route
from .._tool_errors import rejected_call_body
from .._tools_addons_core import Route, manage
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

    async def test_a_refused_branch_of_a_held_repository_is_an_error(
        self, core_route: Route
    ) -> None:
        """A URL with a branch is another repository: git's refusal to clone
        it quotes the held URL, which is not the held repository's refusal."""
        branch = f"{REPO_URL}#missing"
        core_route.supervisor.refuse(
            "POST",
            REPOSITORIES,
            f"git clone --branch=missing --depth=1 -- {REPO_URL} /data/apps/git/x",
        )
        held = Repository(
            slug="x", name="Test apps", source=REPO_URL, url=REPO_URL, maintainer="Test"
        )
        core_route.supervisor.answer(
            "GET", "/store", StoreInfo(repositories=[held], addons=[]).to_dict()
        )

        body = await rejected_call_body(
            manage(core_route.client, action="add_repository", repository=branch)
        )

        assert body["error"]["code"] == "SERVICE_CALL_FAILED"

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

        route.supervisor.answer(
            "GET", "/store", StoreInfo(repositories=[], addons=[]).to_dict()
        )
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
