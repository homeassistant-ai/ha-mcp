"""``ha_manage_app``'s HTTP proxy to an app's web API.

The request takes one of three routes to the target app
(``_tools_addons_core.py``): through Core's ingress view with a session
Supervisor minted (inside the app, the component sends it there), or, with
``port``, straight to that container port. Each test checks what the
app received or what the tool says when the app cannot be reached, refuses
the request, or answers slowly; the checks the proxy makes before any request
and ``python_transform`` on the answer. A check shared with the WebSocket proxy
runs for both.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import pytest
from aiohasupervisor.models import AddonState
from aiohasupervisor.models.ingress import Session
from aiohttp import hdrs
from homeassistant.components.hassio.ingress import HassIOIngress
from homeassistant.core import HomeAssistant

from ha_mcp.client.rest_client import HomeAssistantCommandError

from .._command_faults import registry_lookup_failing
from .._core_client import free_port
from .._core_client import routed_client as routed_client
from .._tool_errors import rejected_call_body
from .._tools_addons_core import SLUG, Route, manage, outwait, timers
from .._tools_addons_core import app_route as app_route
from .._tools_addons_core import bridge_route as bridge_route
from .._tools_addons_core import core_route as core_route
from .._tools_addons_core import core_supervisor as core_supervisor
from .._tools_addons_core import quick_app_http as quick_app_http
from .._tools_addons_core import supervisor as supervisor
from .._tools_addons_core import target_app as target_app

INFO = ("GET", f"/addons/{SLUG}/info")
SESSION = ("POST", "/ingress/session")
# Supervisor's address for an app it knows no container network of.
NO_ADDRESS = "0.0.0.0"
FRONT_DOOR = [{"name": "leave_front_door_open", "type": "bool", "optional": True}]


def _front_door(state: object) -> dict[str, Any]:
    """The app's options and schema for one ``leave_front_door_open`` state:
    saved as True or False, in the schema but never saved (a stock install),
    or not an option of the app at all."""
    if state == "unexposed":
        return {"options": {}, "schema": []}
    if state == "absent":
        return {"options": {}, "schema": FRONT_DOOR}
    return {"options": {"leave_front_door_open": state}, "schema": FRONT_DOOR}


def _suggestions(body: dict[str, Any]) -> list[str]:
    error = body["error"]
    return [error.get("suggestion", ""), *error.get("suggestions", [])]


class TestTheRoute:
    async def test_outside_the_app_the_request_goes_through_cores_ingress(
        self, core_route: Route
    ) -> None:
        """With a session Supervisor minted, and without the user's token."""
        core_route.supervisor.running()

        result = await manage(core_route.client, slug=SLUG, path="/api/test")

        assert result["success"] is True
        [seen] = core_route.target.requests
        assert seen.path == "/api/test"
        seen.assert_core_ingress_mount()
        assert (
            seen.headers["Cookie"]
            == f"ingress_session={core_route.supervisor.sessions[0]}"
        )
        assert "Authorization" not in seen.headers
        assert core_route.supervisor.requests == [INFO, SESSION]

    async def test_inside_the_app_the_component_sends_it_through_cores_ingress(
        self, bridge_route: Route
    ) -> None:
        """Supervisor opens no session for the app; Core opens one for the
        component's request."""
        bridge_route.supervisor.running()
        bridge_route.target.body = "<form></form>"

        result = await manage(
            bridge_route.client,
            slug=SLUG,
            path="/save?q=CI%20%26%20QA",
            method="POST",
            body="a=1&b=2",
            request_headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

        assert result["response"] == "<form></form>"
        [seen] = bridge_route.target.requests
        assert (seen.path, seen.query) == ("/save", [("q", "CI & QA")])
        assert seen.body == "a=1&b=2"
        assert seen.headers["Content-Type"] == "application/x-www-form-urlencoded"
        seen.assert_core_ingress_mount()
        assert seen.headers["Cookie"] == (
            f"ingress_session={bridge_route.supervisor.sessions[0]}"
        )
        assert "Authorization" not in seen.headers
        assert SESSION in bridge_route.supervisor.requests

    async def test_inside_the_app_a_refused_request_carries_cores_code(
        self, hass: HomeAssistant, bridge_route: Route
    ) -> None:
        bridge_route.supervisor.running()
        command = "ha_mcp_tools/app_ingress"

        with registry_lookup_failing(hass, command):
            with pytest.raises(HomeAssistantCommandError) as refused:
                await bridge_route.client.run_ws_command(
                    {"type": command, "slug": SLUG, "path": "/x", "timeout": 5}
                )
            body = await rejected_call_body(
                manage(bridge_route.client, slug=SLUG, path="/x")
            )

        assert body["ha_error_code"] == refused.value.code
        assert body["slug"] == SLUG

    async def test_inside_the_app_a_chunked_answer_arrives_whole(
        self, bridge_route: Route
    ) -> None:
        bridge_route.supervisor.running()
        bridge_route.target.chunks = ["first part, ", "second part"]

        result = await manage(bridge_route.client, slug=SLUG, path="/x")

        assert result["response"] == "first part, second part"

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_an_answer_that_is_not_text_comes_back_as_base64(
        self, routed_client: Route
    ) -> None:
        data = bytes(range(256))
        route = routed_client
        route.supervisor.running()
        route.target.body = data

        result = await manage(route.client, slug=SLUG, path="/x")

        assert result["response"] == base64.b64encode(data).decode()
        assert result["response_encoding"] == "base64"

    async def test_a_transformed_answer_is_not_labelled_base64(
        self, core_route: Route
    ) -> None:
        """A caller told the response is base64 would try to decode a dict."""
        core_route.supervisor.running()
        core_route.target.body = bytes(range(256))

        result = await manage(
            core_route.client,
            slug=SLUG,
            path="/x",
            python_transform="response = {'length': len(response)}",
        )

        assert result["response"] == {"length": 344}
        assert "response_encoding" not in result

    async def test_json_behind_a_byte_order_mark_is_still_parsed(
        self, core_route: Route
    ) -> None:
        """array_patch needs the parsed array, and some servers send the mark."""
        core_route.supervisor.running()
        core_route.target.body = b"\xef\xbb\xbf[1, 2]"
        core_route.target.content_type = "application/json"

        result = await manage(
            core_route.client, slug=SLUG, path="/x", port=core_route.target.port
        )

        assert result["response"] == [1, 2]

    async def test_text_in_its_declared_charset_stays_text(
        self, core_route: Route
    ) -> None:
        """Straight to the app's port: Core's ingress view drops the charset."""
        core_route.supervisor.running()
        core_route.target.body = "café".encode("latin-1")
        core_route.target.content_type = "text/plain; charset=latin-1"

        result = await manage(
            core_route.client, slug=SLUG, path="/x", port=core_route.target.port
        )

        assert result["response"] == "café"
        assert "response_encoding" not in result

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_a_caller_cookie_arrives_beside_the_ingress_session(
        self, routed_client: Route
    ) -> None:
        route = routed_client
        route.supervisor.running()

        await manage(
            route.client,
            slug=SLUG,
            path="/x",
            request_headers={"Cookie": "ingress_session=stale; app_session=s1"},
        )

        # The new session comes last, where it wins over a stale one the
        # caller copied along with the app's cookie.
        [seen] = route.target.requests
        assert seen.headers["Cookie"] == (
            "ingress_session=stale; app_session=s1; "
            f"ingress_session={route.supervisor.sessions[0]}"
        )

    async def test_a_direct_port_request_keeps_the_callers_cookie(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()

        await manage(
            core_route.client,
            slug=SLUG,
            path="/x",
            port=core_route.target.port,
            request_headers={"Cookie": "app_session=s1"},
        )

        [seen] = core_route.target.requests
        assert seen.headers["Cookie"] == "app_session=s1"

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_body_base64_reaches_the_app_unchanged(
        self, routed_client: Route
    ) -> None:
        """Without a media type from the caller it is not sent as JSON."""
        data = bytes(range(256))
        route = routed_client
        route.supervisor.running()

        await manage(
            route.client,
            slug=SLUG,
            path="/upload",
            method="POST",
            body_base64=base64.b64encode(data).decode(),
        )

        [seen] = route.target.requests
        assert seen.body == data
        assert seen.headers.get("Content-Type") != "application/json"

    @pytest.mark.parametrize(
        ("overrides", "parameter"),
        [
            ({"body": "a", "body_base64": "YQ=="}, "body_base64"),
            ({"body_base64": "not base64!"}, "body_base64"),
            ({"body_base64": "é"}, "body_base64"),
        ],
        ids=["with-body", "bad-base64", "not-ascii"],
    )
    async def test_a_body_base64_that_cannot_be_sent_is_refused(
        self, core_route: Route, overrides: dict[str, Any], parameter: str
    ) -> None:
        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, path="/x", method="POST", **overrides)
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert body["parameter"] == parameter
        assert core_route.supervisor.requests == []

    @pytest.mark.parametrize(
        "method",
        [m for m in sorted(hdrs.METH_ALL) if hasattr(HassIOIngress, m.lower())],
    )
    async def test_every_method_cores_ingress_view_takes_reaches_the_app(
        self, core_route: Route, method: str
    ) -> None:
        core_route.supervisor.running()

        result = await manage(core_route.client, slug=SLUG, path="/x", method=method)

        assert (result["status_code"], result["state"]) == (200, "started")
        assert [seen.method for seen in core_route.target.requests] == [method]

    async def test_inside_the_app_an_oversized_answer_is_refused(
        self, bridge_route: Route, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from custom_components.ha_mcp_tools import app_ingress

        monkeypatch.setattr(app_ingress, "MAX_BODY_BYTES", 8)
        bridge_route.supervisor.running()
        bridge_route.target.body = "0123456789"

        body = await rejected_call_body(
            manage(bridge_route.client, slug=SLUG, path="/x")
        )

        assert "exceeds HA-MCP's size limit" in body["error"]["message"]

    async def test_inside_the_app_a_hyphenated_slug_reaches_the_app(
        self, bridge_route: Route
    ) -> None:
        """Supervisor slugs may hold hyphens, as ESPHome beta's does."""
        slug = "5c53de3b_esphome-beta"
        bridge_route.supervisor.running(slug)

        result = await manage(bridge_route.client, slug=slug, path="/x")

        assert result["success"] is True
        assert [seen.path for seen in bridge_route.target.requests] == ["/x"]

    @pytest.mark.parametrize("websocket", [False, True], ids=["http", "websocket"])
    async def test_inside_the_app_without_the_component_ingress_names_it(
        self, app_route: Route, websocket: bool
    ) -> None:
        app_route.supervisor.running()

        body = await rejected_call_body(
            manage(app_route.client, slug=SLUG, path="/x", websocket=websocket)
        )

        assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
        assert "ha_mcp_tools component" in body["error"]["message"]
        assert any("port=" in s for s in _suggestions(body))
        assert app_route.target.requests == []

    async def test_inside_the_app_without_the_component_a_port_still_works(
        self, app_route: Route
    ) -> None:
        app_route.supervisor.running()

        result = await manage(
            app_route.client,
            slug=SLUG,
            path="/flows",
            port=app_route.target.port,
        )

        assert result["success"] is True
        [seen] = app_route.target.requests
        assert seen.path == "/flows"

    async def test_a_direct_port_request_reaches_the_container_without_a_session(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()

        await manage(
            core_route.client, slug=SLUG, path="/flows", port=core_route.target.port
        )

        [seen] = core_route.target.requests
        assert seen.path == "/flows"
        assert "Cookie" not in seen.headers
        assert core_route.supervisor.requests == [INFO]

    async def test_a_session_supervisor_refuses_fails_the_request(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        core_route.supervisor.refuse(*SESSION, "Ingress is not available")

        body = await rejected_call_body(manage(core_route.client, slug=SLUG, path="/x"))

        assert "Ingress is not available" in body["error"]["message"]
        assert core_route.target.requests == []

    @pytest.mark.parametrize(
        ("data", "said"),
        [
            # Core's own command fails on Supervisor's reply without a session.
            (None, "Core refused the ingress session for local_target"),
            (Session(session="").to_dict(), "reply for local_target has no session"),
        ],
        ids=["missing", "empty"],
    )
    async def test_a_session_reply_without_a_token_is_refused(
        self, core_route: Route, data: dict[str, Any] | None, said: str
    ) -> None:
        core_route.supervisor.running()
        core_route.supervisor.answer(*SESSION, data)

        body = await rejected_call_body(manage(core_route.client, slug=SLUG, path="/x"))

        assert said in body["error"]["message"]
        assert core_route.target.requests == []


class TestBeforeTheRequest:
    @pytest.mark.parametrize(
        ("websocket", "direct"),
        [(False, False), (False, True), (True, True)],
        # Core's WebSocket ingress re-encodes the query it forwards
        # (hassio/ingress.py, url.with_query(request.query_string)).
        ids=["http-ingress", "http-direct-port", "websocket-direct-port"],
    )
    async def test_encoded_query_values_arrive_intact(
        self, core_route: Route, websocket: bool, direct: bool
    ) -> None:
        core_route.supervisor.running()
        await manage(
            core_route.client,
            slug=SLUG,
            port=core_route.target.port if direct else None,
            path="/api/test?label=CI+%26+QA&label=A%2BB&tag=%23one",
            websocket=websocket,
        )

        [request] = core_route.target.requests
        assert request.query == [
            ("label", "CI & QA"),
            ("label", "A+B"),
            ("tag", "#one"),
        ]

    async def test_preencoded_form_reaches_the_app_as_a_form(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        await manage(
            core_route.client,
            slug=SLUG,
            path="/config",
            method="POST",
            body="config=a%2Bb+%26+c",
            request_headers={"content-type": "application/x-www-form-urlencoded"},
        )
        [request] = core_route.target.requests
        assert request.body == "config=a%2Bb+%26+c"
        assert [
            v for k, v in request.headers.items() if k.lower() == "content-type"
        ] == ["application/x-www-form-urlencoded"]

    @pytest.mark.parametrize("websocket", [False, True], ids=["http", "websocket"])
    async def test_a_path_that_climbs_out_of_the_app_is_refused(
        self, core_route: Route, websocket: bool
    ) -> None:
        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="api/%2e%2e/secret",
                websocket=websocket,
            )
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert core_route.supervisor.requests == []

    async def test_dots_inside_a_name_are_not_a_climb(self, core_route: Route) -> None:
        core_route.supervisor.running()

        await manage(
            core_route.client,
            slug=SLUG,
            path="..foo/bar?next=../up",
            port=core_route.target.port,
        )

        [seen] = core_route.target.requests
        assert (seen.path, seen.query) == ("/..foo/bar", [("next", "../up")])

    async def test_a_string_body_without_a_media_type_is_sent_as_json(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()

        await manage(core_route.client, slug=SLUG, path="/x", method="POST", body="a=1")

        [seen] = core_route.target.requests
        assert seen.headers["Content-Type"] == "application/json"
        assert seen.body == "a=1"

    async def test_an_app_supervisor_does_not_know_fails_the_request(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.refuse(*INFO, f"App {SLUG} does not exist")

        body = await rejected_call_body(manage(core_route.client, slug=SLUG, path="/x"))

        assert "does not exist" in body["error"]["message"]
        assert core_route.target.requests == []

    async def test_an_app_without_ingress_needs_a_port(self, core_route: Route) -> None:
        core_route.supervisor.running(ingress=False)

        body = await rejected_call_body(manage(core_route.client, slug=SLUG, path="/x"))

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert "does not support Ingress" in body["error"]["message"]

    async def test_an_app_that_is_starting_answers_for_itself(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(state=AddonState.STARTUP)

        await manage(core_route.client, slug=SLUG, path="/settings")

        [seen] = core_route.target.requests
        assert seen.path == "/settings"

    async def test_an_app_without_an_address_is_not_called(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(state=AddonState.STOPPED, ip_address=NO_ADDRESS)

        body = await rejected_call_body(manage(core_route.client, slug=SLUG, path="/x"))

        assert body["error"]["code"] == "SERVICE_CALL_FAILED"
        assert "has no network address (state: stopped)" in body["error"]["message"]
        assert f"slug='{SLUG}', action='start'" in body["error"]["suggestion"]

    @pytest.mark.parametrize("websocket", [False, True], ids=["http", "websocket"])
    @pytest.mark.parametrize("port", [None, 6052], ids=["ingress", "direct-port"])
    async def test_an_app_that_is_not_installed_is_named_as_such(
        self, core_route: Route, websocket: bool, port: int | None
    ) -> None:
        core_route.supervisor.not_installed()

        body = await rejected_call_body(
            manage(
                core_route.client, slug=SLUG, path="/", websocket=websocket, port=port
            )
        )

        assert body["error"]["code"] == "SERVICE_CALL_FAILED"
        assert "is not installed" in body["error"]["message"]
        assert f"slug='{SLUG}', action='install'" in body["error"]["suggestion"]

    async def test_a_port_does_not_excuse_a_missing_address(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(
            ingress=False, state=AddonState.STOPPED, ip_address=NO_ADDRESS
        )

        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, path="/ws", websocket=True, port=6052)
        )

        assert "has no network address" in body["error"]["message"]

    async def test_an_app_without_an_ingress_entry_is_an_internal_error(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(ingress_entry=None)

        body = await rejected_call_body(manage(core_route.client, slug=SLUG, path="/x"))

        assert body["error"]["code"] == "INTERNAL_ERROR"
        assert "ingress_entry" in body["error"]["message"]


class TestUnreachableApp:
    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_a_gateway_error_comes_with_the_apps_state(
        self, routed_client: Route
    ) -> None:
        """A stopped app can keep its address; ingress then answers 502."""
        routed_client.supervisor.running(state=AddonState.STOPPED)
        routed_client.target.status = 502

        body = await rejected_call_body(
            manage(routed_client.client, slug=SLUG, path="/x")
        )

        assert (body["status_code"], body["state"]) == (502, "stopped")

    async def test_a_connection_the_app_closes_is_reported_with_the_apps_state(
        self, core_route: Route
    ) -> None:
        """As an app does that stops while it handles the request."""
        core_route.supervisor.running(state=AddonState.STOPPED)
        core_route.target.closes = True

        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, path="/x", port=core_route.target.port)
        )

        assert body["error"]["code"] == "SERVICE_CALL_FAILED"
        assert body["state"] == "stopped"

    @pytest.mark.parametrize("websocket", [False, True], ids=["http", "websocket"])
    async def test_a_refused_direct_port_suggests_ingress_and_shows_the_state(
        self, core_route: Route, websocket: bool
    ) -> None:
        core_route.supervisor.running(state=AddonState.STOPPED)

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="/x",
                port=free_port(),
                websocket=websocket,
            )
        )

        assert body["error"]["code"] == "CONNECTION_FAILED"
        assert any("route through Ingress" in s for s in _suggestions(body))
        assert body["state"] == "stopped"

    async def test_timeout_bounds_an_answer_that_keeps_trickling(
        self, core_route: Route
    ) -> None:
        """Each chunk arrives in time, so only a deadline on the whole request
        stops a stream that would outlast the caller's timeout."""
        core_route.supervisor.running()
        core_route.target.chunks = ["chunk "] * 60

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="/x",
                timeout=1,
                port=core_route.target.port,
            )
        )

        assert body["error"]["code"] == "TIMEOUT_OPERATION"
        assert body["timeout_seconds"] == 1

    async def test_a_slow_app_times_out_without_blaming_the_route(
        self, core_route: Route, quick_app_http: None
    ) -> None:
        core_route.supervisor.running()
        core_route.target.hang = True

        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, path="/x", timeout=5)
        )

        assert body["error"]["code"] == "TIMEOUT_OPERATION"
        assert body["timeout_seconds"] == 5
        assert "check its status before retrying" in body["error"]["suggestion"]

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_timeout_bounds_a_slow_answer(
        self, hass: HomeAssistant, routed_client: Route
    ) -> None:
        """The wait itself ends at the caller's timeout, not only the number
        the error reports."""
        bridge_route = routed_client
        bridge_route.supervisor.running()
        bridge_route.target.hang = True
        before = timers(hass)
        call = asyncio.create_task(
            manage(bridge_route.client, slug=SLUG, path="/x", timeout=5)
        )
        await bridge_route.target.arrived.wait()

        await outwait(hass, 3, 5, before)

        body = await rejected_call_body(call)
        assert body["error"]["code"] == "TIMEOUT_OPERATION"
        assert body["timeout_seconds"] == 5
        assert body["state"] == "started"


class TestRefusedRequests:
    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_a_method_cores_ingress_view_does_not_take_gets_cores_answer(
        self, routed_client: Route
    ) -> None:
        """The method goes to Core's ingress view as given, from outside the
        app and through the component; Core answers one it does not take."""
        route = routed_client
        route.supervisor.running()

        result = await rejected_call_body(
            manage(route.client, slug=SLUG, path="/x", method="TRACE")
        )

        assert result.get("status_code") == 405, result
        assert route.target.requests == []

    @pytest.mark.parametrize("status", [401, 403])
    async def test_an_ingress_refusal_names_no_port_or_option_the_app_lacks(
        self, core_route: Route, status: int
    ) -> None:
        """Core opened the session for this call, so the hint blames neither the
        session nor the HA token."""
        core_route.supervisor.running(**_front_door("unexposed"), network=None)
        core_route.target.status = status

        result = await rejected_call_body(
            manage(core_route.client, slug=SLUG, path="/x")
        )

        assert result["status_code"] == status
        suggestion = result["suggestion"]
        assert "app (add-on) itself may have refused" in suggestion
        assert f"ha_get_logs(source='supervisor', slug='{SLUG}')" in suggestion
        for wrong in (
            "port=",
            "direct port",
            "leave_front_door_open",
            "session",
            "HA token",
        ):
            assert wrong not in suggestion

    @pytest.mark.parametrize(
        ("status", "front_door", "port_offered", "front_door_offered"),
        [
            (403, "absent", True, True),
            (403, True, True, False),
            (403, "unexposed", True, False),
            (401, "absent", False, False),
        ],
    )
    async def test_only_an_ingress_403_offers_the_port_and_the_shut_front_door(
        self,
        core_route: Route,
        status: int,
        front_door: object,
        port_offered: bool,
        front_door_offered: bool,
    ) -> None:
        core_route.supervisor.running(
            **_front_door(front_door), network={"1880/tcp": None}
        )
        core_route.target.status = status

        result = await rejected_call_body(
            manage(core_route.client, slug=SLUG, path="/x")
        )

        suggestion = result["suggestion"]
        assert "app (add-on) itself may have refused" in suggestion
        assert ("addon_config.ports" in suggestion) is port_offered
        ports = result.get("addon_config", {}).get("ports")
        assert ports == ({"1880/tcp": None} if port_offered else None)
        assert ("leave_front_door_open" in suggestion) is front_door_offered

    @pytest.mark.parametrize(
        ("host_network", "port_named"), [(True, "host port"), (False, "container port")]
    )
    async def test_only_a_host_network_app_is_told_to_map_its_port(
        self, core_route: Route, host_network: bool, port_named: str
    ) -> None:
        """An app on the bridge network answers on its container port without a
        host port; one on the host network opens no port until it has one."""
        core_route.supervisor.running(
            network={"1880/tcp": None}, host_network=host_network
        )
        core_route.target.status = 403

        result = await rejected_call_body(
            manage(core_route.client, slug=SLUG, path="/x")
        )

        suggestion = result["suggestion"]
        assert f"with its {port_named} in addon_config.ports" in suggestion
        assert ("Configuration > Network" in suggestion) is host_network

    @pytest.mark.parametrize(
        ("status", "front_door", "offered"),
        [
            (401, False, True),
            (401, "unexposed", False),
            (403, "absent", True),
            (403, True, False),
        ],
    )
    async def test_a_direct_port_refusal_offers_the_front_door_only_when_shut(
        self, core_route: Route, status: int, front_door: object, offered: bool
    ) -> None:
        core_route.supervisor.running(
            **_front_door(front_door), network={"1880/tcp": 1880}
        )
        core_route.target.status = status

        result = await rejected_call_body(
            manage(
                core_route.client, slug=SLUG, path="/flows", port=core_route.target.port
            )
        )

        suggestion = result["suggestion"]
        if offered:
            assert "options={'leave_front_door_open': True}" in suggestion
            assert f"ha_manage_app(slug='{SLUG}', action='restart')" in suggestion
            assert "security trade-off" in suggestion
        else:
            assert "leave_front_door_open" not in suggestion
            assert "app's own authentication and access-control" in suggestion
        assert "ingress session" not in suggestion.lower()

    @pytest.mark.parametrize(
        ("status", "direct_port", "front_door", "shown"),
        [
            (403, False, "unexposed", None),
            (403, False, "absent", {"leave_front_door_open": False}),
            (401, True, True, {"leave_front_door_open": True}),
        ],
    )
    async def test_a_refusal_never_shows_the_apps_other_options(
        self,
        core_route: Route,
        status: int,
        direct_port: bool,
        front_door: object,
        shown: dict[str, bool] | None,
    ) -> None:
        """The caller asked for a page, not the options, so a password among them
        stays out of the error with secret redaction off too."""
        app = _front_door(front_door)
        password = {"name": "github_pat", "type": "string", "format": "password"}
        core_route.supervisor.running(
            options={**app["options"], "github_pat": "github_pat_LIVESECRETVALUE"},
            schema=[*app["schema"], password],
        )
        core_route.target.status = status

        result = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="/x",
                port=core_route.target.port if direct_port else None,
            )
        )

        assert "LIVESECRETVALUE" not in str(result)
        assert result["addon_config"].get("options") == shown


class TestTransform:
    async def test_a_transform_reshapes_a_json_array(self, core_route: Route) -> None:
        core_route.supervisor.running()
        core_route.target.body = [{"id": 1, "name": "alice"}, {"id": 2, "name": "bob"}]

        result = await manage(
            core_route.client,
            slug=SLUG,
            path="/users",
            python_transform="response = [u['id'] for u in response]",
        )

        assert (result["response"], result["transformed"]) == ([1, 2], True)

    async def test_a_transform_edits_a_json_object_in_place(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        core_route.target.body = {"status": "ok", "details": "..." * 100}

        result = await manage(
            core_route.client,
            slug=SLUG,
            path="/status",
            python_transform="del response['details']",
        )

        assert result["response"] == {"status": "ok"}

    @pytest.mark.parametrize(("method", "warned"), [("POST", True), ("GET", False)])
    async def test_a_transform_that_fails_after_a_write_says_the_write_went_out(
        self, core_route: Route, method: str, warned: bool
    ) -> None:
        """Fixing the expression and repeating the call would write again."""
        core_route.supervisor.running()

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="/x",
                method=method,
                python_transform="response = nope",
            )
        )

        assert [seen.method for seen in core_route.target.requests] == [method]
        assert ("warnings" in body) is warned

    @pytest.mark.parametrize(
        ("expression", "reported"),
        [
            ("open('/etc/passwd')", "Expression validation failed"),
            ("response['missing']['key'] = 1", "Expression raised at runtime"),
        ],
    )
    async def test_a_broken_transform_is_refused(
        self, core_route: Route, expression: str, reported: str
    ) -> None:
        core_route.supervisor.running()

        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, path="/x", python_transform=expression)
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert reported in body["error"]["message"]
