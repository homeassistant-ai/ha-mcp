"""``ha_get_app``'s reads and ``ha_manage_app``'s config mode.

Each test runs the tool against the stand-in Supervisor
(``_tools_addons_core.py``) outside the app: the installed and available
listings with their statistics, the options write that merges with what the
app already has, and the ``redact_secrets`` toggle on both (issue 2157).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
import voluptuous as vol
from aiohasupervisor.models import (
    AddonsStats,
    AddonStage,
    AddonState,
    CpuArch,
    InstalledAddon,
    Repository,
    StoreAddon,
    StoreInfo,
)
from aiohasupervisor.models.addons import AddonsConfigValidate, AddonsList
from voluptuous.humanize import humanize_error

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.redaction import (
    REDACTED_EMPTY,
    REDACTED_OPTIONS,
    REDACTED_SET,
    known_secret_values,
)

from .._tool_errors import rejected_call_body
from .._tools_addons_core import SLUG, Route, app_info, manage, options_refusal, read
from .._tools_addons_core import core_route as core_route
from .._tools_addons_core import core_supervisor as core_supervisor
from .._tools_addons_core import fresh_secrets as fresh_secrets
from .._tools_addons_core import supervisor as supervisor
from .._tools_addons_core import target_app as target_app

INFO = f"/addons/{SLUG}/info"
OPTIONS = f"/addons/{SLUG}/options"
LIVE_SECRET = "github_pat_LIVESECRETVALUE"


def _field(
    name: str, type_: str = "string", *, required: bool = True, **extra: Any
) -> dict[str, Any]:
    """One entry of an app's ``schema`` as Supervisor renders it for the UI
    (``UiOptions``): an option of ``type_``."""
    return {"name": name, "required": required, "type": type_} | extra


SECRET_SCHEMA = [
    _field("github_pat", format="password"),
    _field("log_level", "select", options=["info", "debug"]),
    _field("empty_pw", format="password"),
]
SECRET_OPTIONS = {
    "github_pat": LIVE_SECRET,
    "log_level": "info",
    "empty_pw": "",
    "unlisted": "no schema entry",
}


def _installed(slug: str, state: AddonState) -> InstalledAddon:
    return InstalledAddon(
        advanced=False,
        available=True,
        build=False,
        description=f"The {slug} app",
        homeassistant=None,
        icon=False,
        logo=False,
        name=slug.title(),
        repository="local",
        slug=slug,
        stage=AddonStage.STABLE,
        update_available=False,
        url=None,
        version_latest="1.0",
        version="1.0",
        detached=False,
        state=state,
    )


def _store_app(slug: str, version_latest: str, version: str | None) -> StoreAddon:
    """A ``/store`` entry: ``version`` is the installed one, null if absent."""
    return StoreAddon(
        advanced=False,
        available=True,
        build=False,
        description=f"The {slug} app",
        homeassistant=None,
        icon=False,
        logo=False,
        name=slug.title(),
        repository="core",
        slug=slug,
        stage=AddonStage.STABLE,
        update_available=version is not None and version != version_latest,
        url=None,
        version_latest=version_latest,
        version=version,
        arch=[CpuArch.AMD64],
        documentation=False,
        installed=version is not None,
    )


def _stats(**changes: Any) -> dict[str, Any]:
    """``GET /addons/<slug>/stats`` as Supervisor answers it."""
    stats = AddonsStats(
        cpu_percent=0.0,
        memory_usage=0,
        memory_limit=1024,
        memory_percent=0.0,
        network_rx=0,
        network_tx=0,
        blk_read=0,
        blk_write=0,
    )
    return replace(stats, **changes).to_dict()


def _listing(*apps: InstalledAddon) -> dict[str, Any]:
    """``GET /addons`` as Supervisor answers it."""
    return AddonsList(addons=list(apps)).to_dict()


class TestListings:
    async def test_the_installed_listing_keeps_every_field_supervisor_lists(
        self, core_route: Route
    ) -> None:
        """An agent sees the version an update would bring, and whether the
        app can still run here, as Supervisor reports them."""
        app = replace(
            _installed("matter", AddonState.STARTED),
            version_latest="2.0",
            update_available=True,
            available=False,
        )
        core_route.supervisor.answer("GET", "/addons", _listing(app))

        result = await read(core_route.client)

        assert result["addons"] == [app.to_dict()]

    async def test_the_available_listing_keeps_every_field_supervisor_lists(
        self, core_route: Route
    ) -> None:
        """An installed store entry keeps both its installed and its latest
        version, and each repository its own fields."""
        store = StoreInfo(
            repositories=[
                Repository(
                    slug="core",
                    name="Official apps",
                    source="core",
                    url="https://home-assistant.io/addons",
                    maintainer="Home Assistant",
                )
            ],
            addons=[
                _store_app("core_mosquitto", "6.5.2", "6.5.1"),
                _store_app("core_never", "1.4.0", None),
            ],
        )
        core_route.supervisor.answer("GET", "/store", store.to_dict())

        result = await read(core_route.client, source="available")

        assert result["addons"] == store.to_dict()["addons"]
        assert result["repositories"] == store.to_dict()["repositories"]

    async def test_an_empty_repository_filter_lists_every_store_app(
        self, core_route: Route
    ) -> None:
        store = StoreInfo(
            repositories=[], addons=[_store_app("core_mosquitto", "6.5.2", None)]
        )
        core_route.supervisor.answer("GET", "/store", store.to_dict())

        result = await read(core_route.client, source="available", repository="")

        assert result["addons"] == store.to_dict()["addons"]

    async def test_a_repository_filter_lists_only_its_apps(
        self, core_route: Route
    ) -> None:
        wanted = replace(_store_app("abc_puppet", "1.0", None), repository="abc")
        apps = [_store_app("core_mosquitto", "6.5.2", None), wanted]
        store = StoreInfo(repositories=[], addons=apps)
        core_route.supervisor.answer("GET", "/store", store.to_dict())

        result = await read(core_route.client, source="available", repository="abc")

        assert [app["slug"] for app in result["addons"]] == ["abc_puppet"]

    async def test_a_query_matches_the_name_or_the_description_in_any_case(
        self, core_route: Route
    ) -> None:
        blank = _store_app("core_other", "1.0", None)
        apps = [
            replace(blank, slug="by_name", name="MQTT Broker"),
            replace(blank, slug="by_description", description="Runs a Broker"),
            blank,
        ]
        store = StoreInfo(repositories=[], addons=apps)
        core_route.supervisor.answer("GET", "/store", store.to_dict())

        result = await read(core_route.client, source="available", query="bROKER")

        found = [app["slug"] for app in result["addons"]]
        assert found == ["by_name", "by_description"]

    @pytest.mark.parametrize(
        ("names", "arguments"),
        [
            ("repository and query", {"repository": "core", "query": "mosquitto"}),
            ("query", {"query": "mosquitto", "source": "available", "slug": SLUG}),
            ("include_stats", {"include_stats": True, "source": "available"}),
            ("include_stats", {"include_stats": True, "slug": SLUG}),
        ],
    )
    async def test_an_argument_the_read_cannot_use_is_refused(
        self, core_route: Route, names: str, arguments: dict[str, Any]
    ) -> None:
        body = await rejected_call_body(read(core_route.client, **arguments))

        assert f"cannot use {names}: " in body["error"]["message"]
        assert body["parameter"] == names.split(maxsplit=1)[0]
        assert core_route.supervisor.requests == []

    async def test_an_app_that_failed_is_not_counted_as_stopped(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.answer(
            "GET",
            "/addons",
            _listing(
                _installed("matter", AddonState.ERROR),
                _installed("parked", AddonState.STOPPED),
            ),
        )

        result = await read(core_route.client)

        assert result["summary"]["states"] == {"error": 1, "stopped": 1}

    async def test_statistics_are_whole_and_a_refusal_is_supervisors(
        self, core_route: Route
    ) -> None:
        sup = core_route.supervisor
        sup.answer(
            "GET",
            "/addons",
            _listing(
                _installed("matter", AddonState.STARTUP),
                _installed("parked", AddonState.STOPPED),
            ),
        )
        measured = _stats(cpu_percent=0.5, network_rx=7, blk_write=9)
        sup.answer("GET", "/addons/matter/stats", measured)
        sup.refuse("GET", "/addons/parked/stats", "App parked is not running")

        result = await read(core_route.client, include_stats=True)

        stats = {entry["slug"]: entry["stats"] for entry in result["addons"]}
        assert stats == {"matter": measured, "parked": None}
        [warning] = result["warnings"]
        assert warning.startswith("Statistics unavailable for app 'parked': ")
        assert warning.endswith("App parked is not running")

    async def test_one_apps_failed_statistics_leave_the_others(
        self, core_route: Route
    ) -> None:
        sup = core_route.supervisor
        sup.answer(
            "GET",
            "/addons",
            _listing(
                _installed("matter", AddonState.STARTED),
                _installed("music", AddonState.STARTED),
            ),
        )
        sup.refuse("GET", "/addons/matter/stats", "Connection reset")
        sup.answer("GET", "/addons/music/stats", _stats(memory_percent=10.8))

        result = await read(core_route.client, include_stats=True)

        stats = {entry["slug"]: entry["stats"] for entry in result["addons"]}
        assert stats["matter"] is None
        assert stats["music"]["memory_percent"] == 10.8
        [warning] = result["warnings"]
        assert warning.startswith("Statistics unavailable for app 'matter'")

    async def test_a_listing_without_statistics_carries_none(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.answer(
            "GET", "/addons", _listing(_installed("matter", AddonState.STARTED))
        )

        result = await read(core_route.client)

        assert "stats" not in result["addons"][0]
        assert core_route.supervisor.requests == [("GET", "/addons")]


class TestConfigMode:
    async def test_clearing_one_optional_setting_preserves_its_siblings(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(
            options={"name": "keep", "labels": ["office"]},
            schema=[_field("name"), _field("labels", multiple=True, required=False)],
        )
        core_route.supervisor.answer("POST", OPTIONS, {})
        await manage(core_route.client, slug=SLUG, options={"labels": None})
        assert core_route.supervisor.sent("POST", OPTIONS) == [
            {"options": {"name": "keep"}}
        ]

    async def test_native_configuration_can_replace_options_and_clear_audio(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(
            options={"kept": "old", "optional": "omit"},
            schema=[_field("kept"), _field("optional", required=False)],
        )
        core_route.supervisor.answer("POST", OPTIONS, {})
        await manage(
            core_route.client,
            slug=SLUG,
            configuration={
                "options": {"kept": "new"},
                "audio_input": None,
                "ingress_panel": False,
            },
        )
        assert core_route.supervisor.sent("POST", OPTIONS + "/validate") == [
            {"kept": "new"}
        ]
        assert core_route.supervisor.sent("POST", OPTIONS) == [
            {"options": {"kept": "new"}, "audio_input": None, "ingress_panel": False}
        ]

    async def test_supervisor_validation_failure_prevents_an_option_write(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(
            options={"name": "original"}, schema=[_field("name")]
        )
        core_route.supervisor.answer(
            "POST",
            OPTIONS + "/validate",
            AddonsConfigValidate(
                valid=False, message="invalid candidate", pwned=False
            ).to_dict(),
        )
        result = await rejected_call_body(
            manage(core_route.client, slug=SLUG, options={"name": "invalid"})
        )
        assert "invalid candidate" in result["error"]["message"]
        assert core_route.supervisor.sent("POST", OPTIONS) == []

    @pytest.mark.usefixtures("redact_on", "fresh_secrets")
    async def test_a_refused_change_does_not_show_a_saved_secret(
        self, core_route: Route
    ) -> None:
        """Supervisor prints the options it refuses, the saved ones among them,
        and cuts them off inside this one."""
        secret = "k9" * 300
        core_route.supervisor.running(
            options={"num": 1, "pw": secret},
            schema=[_field("pw", format="password"), _field("num", "integer")],
        )
        message = options_refusal({"num": "x", "pw": secret}, "expected int")
        core_route.supervisor.answer(
            "POST",
            OPTIONS + "/validate",
            AddonsConfigValidate(valid=False, message=message, pwned=False).to_dict(),
        )

        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, options={"num": "x"})
        )

        assert body["error"]["message"] == f"expected int. Got {REDACTED_OPTIONS}"

    @pytest.mark.usefixtures("redact_on")
    async def test_a_change_refused_at_the_save_does_not_show_a_saved_secret(
        self, core_route: Route
    ) -> None:
        """Only the save reloads secrets.yaml, so it can refuse what the check
        before it accepted."""
        saved = {"num": 1, "pw": "q7w"}
        sup = core_route.supervisor
        sup.running(
            options=saved,
            schema=[_field("pw", format="password"), _field("num", "integer")],
        )
        verdict = AddonsConfigValidate(valid=True, message="", pwned=False)
        sup.answer("POST", OPTIONS + "/validate", verdict.to_dict())
        refusal = f"App {SLUG} has invalid options: Unknown secret '{{port}}'"
        sup.refuse("POST", OPTIONS, options_refusal(saved, refusal))

        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, options={"num": 2})
        )

        assert f"{refusal}. Got {REDACTED_OPTIONS}" in body["error"]["message"]

    @pytest.mark.usefixtures("redact_on")
    async def test_a_refused_setting_keeps_the_value_it_was_given(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        setting = {"mqtt": {"host": "a"}}
        refusal = humanize_error(setting, vol.Invalid("extra keys", ["mqtt"]))
        core_route.supervisor.refuse("POST", OPTIONS, refusal)

        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, configuration=setting)
        )

        assert ". Got {'host': 'a'}" in body["error"]["message"]

    async def test_reset_submits_native_null_without_validating_old_options(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        core_route.supervisor.answer("POST", OPTIONS, {})
        await manage(core_route.client, slug=SLUG, configuration={"options": None})
        assert core_route.supervisor.sent("POST", OPTIONS) == [{"options": None}]
        assert core_route.supervisor.sent("POST", OPTIONS + "/validate") == []

    async def test_options_are_merged_with_the_current_ones_before_the_write(
        self, core_route: Route
    ) -> None:
        """Supervisor validates the full options, so a partial write would fail."""
        core_route.supervisor.running(
            options={"required_key": "kept", "log_level": "info"},
            schema=[_field("required_key"), _field("log_level")],
        )
        core_route.supervisor.answer("POST", OPTIONS, {})

        result = await manage(
            core_route.client, slug=SLUG, options={"log_level": "debug"}
        )

        assert core_route.supervisor.sent("POST", OPTIONS) == [
            {"options": {"required_key": "kept", "log_level": "debug"}}
        ]
        assert result["status"] == "pending_restart"
        assert result["submitted_fields"] == ["options"]
        assert "ignored_fields" not in result

    async def test_a_stopped_app_reports_its_state_and_waits_for_no_restart(
        self, core_route: Route
    ) -> None:
        """The state comes from Supervisor; only a started app has a restart
        to wait for, as the Apps page offers one only then."""
        core_route.supervisor.running(
            state=AddonState.STOPPED,
            options={"log_level": "info"},
            schema=[_field("log_level")],
        )
        core_route.supervisor.answer("POST", OPTIONS, {})

        result = await manage(
            core_route.client, slug=SLUG, options={"log_level": "debug"}
        )

        assert result["state"] == "stopped"
        assert "status" not in result
        assert core_route.supervisor.sent("POST", OPTIONS) == [
            {"options": {"log_level": "debug"}}
        ]

    async def test_a_nested_option_keeps_its_siblings(self, core_route: Route) -> None:
        core_route.supervisor.running(
            options={
                "ssh": {"sftp": False, "authorized_keys": ["key1"]},
                "log_level": "info",
            },
            schema=[
                {
                    "name": "ssh",
                    "type": "schema",
                    "optional": True,
                    "multiple": False,
                    "schema": [
                        _field("sftp", "boolean"),
                        _field("authorized_keys", multiple=True),
                    ],
                },
                _field("log_level"),
            ],
        )
        core_route.supervisor.answer("POST", OPTIONS, {})

        await manage(core_route.client, slug=SLUG, options={"ssh": {"sftp": True}})

        [sent] = core_route.supervisor.sent("POST", OPTIONS)
        assert sent["options"] == {
            "ssh": {"sftp": True, "authorized_keys": ["key1"]},
            "log_level": "info",
        }

    async def test_an_option_supervisor_did_not_store_is_named(
        self, core_route: Route
    ) -> None:
        """The options go to Supervisor as given. It accepts an option its
        schema lacks and stores the options without it; the info read after
        the save names what it left out."""
        core_route.supervisor.running(
            options={"log_level": "info"}, schema=[_field("log_level")]
        )
        core_route.supervisor.answer("POST", OPTIONS, {})
        core_route.supervisor.answer(
            "GET",
            f"/addons/{SLUG}/info",
            app_info(
                SLUG, options={"log_level": "debug"}, schema=[_field("log_level")]
            ),
        )

        result = await manage(
            core_route.client,
            slug=SLUG,
            options={"log_level": "debug", "zombie_field": "ghost"},
        )

        assert core_route.supervisor.sent("POST", OPTIONS) == [
            {"options": {"log_level": "debug", "zombie_field": "ghost"}}
        ]
        assert result["ignored_fields"] == ["zombie_field"]

    async def test_a_failed_read_after_the_save_keeps_the_save_reported(
        self, core_route: Route
    ) -> None:
        """Supervisor stored the options; a refused info read after it is a
        warning, since repeating the save would write them again."""
        core_route.supervisor.running(
            options={"log_level": "info"}, schema=[_field("log_level")]
        )
        core_route.supervisor.answer("POST", OPTIONS, {})
        core_route.supervisor.refuse("GET", INFO, "Supervisor is busy", 500)

        result = await manage(
            core_route.client, slug=SLUG, options={"log_level": "debug"}
        )

        assert result["success"] is True
        assert len(core_route.supervisor.sent("POST", OPTIONS)) == 1
        assert any("Supervisor is busy" in w for w in result["warnings"])
        assert "ignored_fields" not in result

    async def test_an_option_new_to_the_app_that_supervisor_stored_is_not_named(
        self, core_route: Route
    ) -> None:
        """``ignored_fields`` is read from the options Supervisor stored after
        the save: an option the app did not have before, which Supervisor
        stores, is not in it."""
        schema = [_field("log_level"), _field("extra")]
        core_route.supervisor.running(options={"log_level": "info"}, schema=schema)
        core_route.supervisor.answer("POST", OPTIONS, {})
        core_route.supervisor.answer(
            "GET",
            f"/addons/{SLUG}/info",
            app_info(SLUG, options={"log_level": "info", "extra": "x"}, schema=schema),
        )

        result = await manage(core_route.client, slug=SLUG, options={"extra": "x"})

        assert "ignored_fields" not in result

    async def test_the_restart_notice_follows_the_state_after_the_save(
        self, core_route: Route
    ) -> None:
        """An app started while its options were saved waits for a restart:
        the state is the one Supervisor reports after the save."""
        core_route.supervisor.running(
            state=AddonState.STOPPED,
            options={"log_level": "info"},
            schema=[_field("log_level")],
        )
        core_route.supervisor.answer("POST", OPTIONS, {})
        core_route.supervisor.answer(
            "GET",
            f"/addons/{SLUG}/info",
            app_info(
                SLUG, options={"log_level": "debug"}, schema=[_field("log_level")]
            ),
        )

        result = await manage(
            core_route.client, slug=SLUG, options={"log_level": "debug"}
        )

        assert result["status"] == "pending_restart"

    async def test_settings_that_need_no_restart_are_written_as_given(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.answer("POST", OPTIONS, {})

        result = await manage(
            core_route.client,
            slug=SLUG,
            boot="manual",
            auto_update=False,
            watchdog=True,
        )

        assert core_route.supervisor.requests == [("POST", OPTIONS)]
        assert core_route.supervisor.sent("POST", OPTIONS) == [
            {"boot": "manual", "auto_update": False, "watchdog": True}
        ]
        assert result["success"] is True

    async def test_a_port_mapping_needs_a_restart(self, core_route: Route) -> None:
        core_route.supervisor.running()
        core_route.supervisor.answer("POST", OPTIONS, {})

        result = await manage(core_route.client, slug=SLUG, network={"5800/tcp": 8082})

        assert core_route.supervisor.sent("POST", OPTIONS) == [
            {"network": {"5800/tcp": 8082}}
        ]
        assert result["status"] == "pending_restart"

    async def test_every_config_field_goes_in_one_write(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(schema=[_field("log_level")])
        core_route.supervisor.answer("POST", OPTIONS, {})

        result = await manage(
            core_route.client,
            slug=SLUG,
            options={"log_level": "debug"},
            boot="manual",
            auto_update=False,
            watchdog=True,
            network={"8080/tcp": 9090},
        )

        assert core_route.supervisor.requests == [
            ("GET", INFO),
            ("POST", OPTIONS + "/validate"),
            ("POST", OPTIONS),
            ("GET", INFO),
        ]
        fields = {"options", "boot", "auto_update", "watchdog", "network"}
        assert set(core_route.supervisor.sent("POST", OPTIONS)[0]) == fields
        assert set(result["submitted_fields"]) == fields

    @pytest.mark.parametrize(
        ("overrides", "named"),
        [
            ({"path": "/api/events", "options": {"k": "v"}}, "Cannot combine"),
            ({}, "Must provide either 'path'"),
            ({"path": ""}, "'path' must not be empty"),
            ({"path": "/flows", "message_limit": 10}, "WebSocket mode"),
            ({"path": "/flows", "subprotocols": ["tty"]}, "subprotocols"),
            ({"path": "/flows", "send_messages": ["x"]}, "send_messages"),
            ({"path": "/flows", "summarize": True}, "summarize=True"),
            ({"path": "/flows", "wait_for_close": False}, "wait_for_close=False"),
            ({"auto_update": False, "method": "DELETE"}, "method="),
        ],
        ids=[
            "path-and-config",
            "neither",
            "empty-path",
            "ws-param",
            "ws-subprotocols",
            "ws-send-messages",
            "ws-summarize",
            "ws-wait-for-close",
            "proxy-param",
        ],
    )
    async def test_an_ambiguous_or_invalid_call_is_refused(
        self,
        unreachable_client: HomeAssistantClient,
        overrides: dict[str, Any],
        named: str,
    ) -> None:
        body = await rejected_call_body(
            manage(unreachable_client, slug=SLUG, **overrides)
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert named in body["error"]["message"]

    async def test_a_configuration_placeholder_is_refused_naming_configuration(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(
            options={"token": LIVE_SECRET}, schema=[_field("token", format="password")]
        )

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                configuration={"options": {"token": REDACTED_SET}},
            )
        )

        assert body["parameter"] == "configuration"
        assert "token" in body["error"]["message"]
        assert core_route.supervisor.sent("POST", OPTIONS) == []

    async def test_a_replacement_names_the_option_supervisor_did_not_store(
        self, core_route: Route
    ) -> None:
        """A replacement goes to Supervisor as given too; the info read after
        the save names the option it left out."""
        core_route.supervisor.running(options={"kept": "x"}, schema=[_field("kept")])
        core_route.supervisor.answer("POST", OPTIONS, {})
        core_route.supervisor.answer(
            "GET",
            INFO,
            app_info(SLUG, options={"kept": "y"}, schema=[_field("kept")]),
        )

        result = await manage(
            core_route.client,
            slug=SLUG,
            configuration={"options": {"kept": "y", "bogus": 1}},
        )

        assert core_route.supervisor.sent("POST", OPTIONS) == [
            {"options": {"kept": "y", "bogus": 1}}
        ]
        assert result["ignored_fields"] == ["bogus"]
        assert "Supervisor did not store bogus" in " ".join(result["warnings"])

    async def test_a_configuration_validation_failure_names_configuration(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(options={"kept": "x"}, schema=[_field("kept")])
        core_route.supervisor.answer(
            "POST",
            OPTIONS + "/validate",
            AddonsConfigValidate(
                valid=False, message="expected int", pwned=False
            ).to_dict(),
        )

        body = await rejected_call_body(
            manage(
                core_route.client, slug=SLUG, configuration={"options": {"kept": "y"}}
            )
        )

        assert body["parameter"] == "configuration"
        assert body["slug"] == SLUG
        assert core_route.supervisor.sent("POST", OPTIONS) == []

    @pytest.mark.parametrize(
        "call",
        [
            {"configuration": {"options": "x"}},
            {"configuration": {"watchdog": True}, "boot": "auto"},
            {"configuration": {}},
        ],
        ids=["options-not-an-object", "with-a-partial-field", "empty"],
    )
    async def test_a_malformed_configuration_is_refused_before_supervisor(
        self, unreachable_client: HomeAssistantClient, call: dict[str, Any]
    ) -> None:
        body = await rejected_call_body(manage(unreachable_client, slug=SLUG, **call))

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert body["parameter"] == "configuration"

    async def test_protection_mode_is_saved_by_its_own_endpoint(
        self, core_route: Route
    ) -> None:
        security = f"/addons/{SLUG}/security"
        core_route.supervisor.answer("POST", security, {})

        result = await manage(
            core_route.client, slug=SLUG, configuration={"protected": False}
        )

        assert result["submitted_fields"] == ["protected"]
        assert core_route.supervisor.requests == [("POST", security)]
        assert core_route.supervisor.sent("POST", security) == [{"protected": False}]

    async def test_a_refused_protection_change_says_what_was_already_saved(
        self, core_route: Route
    ) -> None:
        """Supervisor keeps protection mode to its admin role."""
        security = f"/addons/{SLUG}/security"
        core_route.supervisor.answer("POST", OPTIONS, {})
        core_route.supervisor.refuse("POST", security, "403: Forbidden", status=403)

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                configuration={"watchdog": True, "protected": False},
            )
        )

        assert (body["saved_fields"], body["not_applied"]) == (
            ["watchdog"],
            ["protected"],
        )
        assert core_route.supervisor.sent("POST", OPTIONS) == [{"watchdog": True}]

    async def test_a_lost_protection_reply_leaves_protection_unconfirmed(
        self, core_route: Route
    ) -> None:
        """Supervisor may have applied it; only a read can tell."""
        security = f"/addons/{SLUG}/security"
        core_route.supervisor.answer("POST", OPTIONS, {})
        core_route.supervisor.drop("POST", security)

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                configuration={"watchdog": True, "protected": False},
            )
        )

        assert body["outcome"] == "unknown"
        assert (body["saved_fields"], body["unconfirmed"]) == (
            ["watchdog"],
            ["protected"],
        )
        assert "not_applied" not in body

    async def test_an_audio_change_waits_for_a_restart(self, core_route: Route) -> None:
        core_route.supervisor.running()
        core_route.supervisor.answer("POST", OPTIONS, {})

        result = await manage(
            core_route.client, slug=SLUG, configuration={"audio_output": "default"}
        )

        assert result["status"] == "pending_restart"

    @pytest.mark.parametrize(
        ("call", "said"),
        [
            ({"action_options": {"backup": True}}, "only to these actions"),
            (
                {"action": "check_updates", "action_options": {"backup": True}},
                "only to these actions",
            ),
            (
                {"action": "update", "action_options": {"background": True}},
                "background=true",
            ),
        ],
        ids=["no-action", "store-action", "background"],
    )
    async def test_action_options_outside_hamcps_policy_are_refused(
        self,
        unreachable_client: HomeAssistantClient,
        call: dict[str, Any],
        said: str,
    ) -> None:
        body = await rejected_call_body(manage(unreachable_client, slug=SLUG, **call))

        assert body["parameter"] == "action_options"
        assert said in body["error"]["message"]


class TestRedaction:
    """``redact_secrets`` hides an app's password options on read and keeps a
    redacted read from being written back."""

    async def test_password_options_are_hidden_and_the_schema_kept(
        self, core_route: Route, redact_on: None, fresh_secrets: None
    ) -> None:
        core_route.supervisor.running(options=SECRET_OPTIONS, schema=SECRET_SCHEMA)

        result = await read(core_route.client, slug=SLUG)

        assert result["addon"]["options"] == {
            "github_pat": REDACTED_SET,
            "log_level": "info",
            "empty_pw": REDACTED_EMPTY,
            "unlisted": "no schema entry",
        }
        assert result["addon"]["schema"] == SECRET_SCHEMA

    async def test_a_read_secret_is_remembered_for_the_scrub(
        self, core_route: Route, redact_on: None, fresh_secrets: None
    ) -> None:
        core_route.supervisor.running(options=SECRET_OPTIONS, schema=SECRET_SCHEMA)

        await read(core_route.client, slug=SLUG)

        assert LIVE_SECRET in known_secret_values()

    async def test_without_redaction_the_app_is_returned_as_sent(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(options=SECRET_OPTIONS, schema=SECRET_SCHEMA)

        result = await read(core_route.client, slug=SLUG)

        assert result["addon"]["options"] == SECRET_OPTIONS

    @pytest.mark.parametrize("redacting", [True, False])
    async def test_a_redaction_placeholder_is_never_written_back(
        self, core_route: Route, request: pytest.FixtureRequest, redacting: bool
    ) -> None:
        """Also with redaction off: a placeholder read while it was on must
        not overwrite the credential."""
        if redacting:
            request.getfixturevalue("redact_on")

        body = await rejected_call_body(
            manage(core_route.client, slug=SLUG, options={"github_pat": REDACTED_SET})
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert "github_pat" in body["error"]["message"]
        assert core_route.supervisor.requests == []

    async def test_a_write_keeps_the_live_secret_and_remembers_it(
        self, core_route: Route, redact_on: None, fresh_secrets: None
    ) -> None:
        core_route.supervisor.running(options=SECRET_OPTIONS, schema=SECRET_SCHEMA)
        core_route.supervisor.answer("POST", OPTIONS, {})

        await manage(core_route.client, slug=SLUG, options={"log_level": "debug"})

        [sent] = core_route.supervisor.sent("POST", OPTIONS)
        assert sent["options"]["github_pat"] == LIVE_SECRET
        assert LIVE_SECRET in known_secret_values()

    async def test_a_newly_written_password_is_remembered(
        self, core_route: Route, redact_on: None, fresh_secrets: None
    ) -> None:
        core_route.supervisor.running(options=SECRET_OPTIONS, schema=SECRET_SCHEMA)
        core_route.supervisor.answer("POST", OPTIONS, {})

        await manage(
            core_route.client, slug=SLUG, options={"github_pat": "github_pat_BRANDNEW"}
        )

        # The replaced value may still be in logs captured before the write.
        assert {"github_pat_BRANDNEW", LIVE_SECRET} <= set(known_secret_values())

    async def test_an_app_without_a_schema_has_every_option_hidden(
        self, core_route: Route, redact_on: None, fresh_secrets: None
    ) -> None:
        core_route.supervisor.running(
            options={"maybe_pw": "hunter2secret"}, schema=None
        )

        result = await read(core_route.client, slug=SLUG)

        assert result["addon"]["options"] == {"maybe_pw": REDACTED_SET}
        assert len(result["warnings"]) == 1

    async def test_the_default_options_of_an_app_not_installed_are_shown(
        self, core_route: Route, redact_on: None, fresh_secrets: None
    ) -> None:
        """They come from the app's published configuration, not from a user."""
        core_route.supervisor.not_installed(password="", port=1883)

        result = await read(core_route.client, slug=SLUG)

        assert result["addon"]["options"] == {"password": "", "port": 1883}
        assert "warnings" not in result

    async def test_an_app_without_options_needs_no_warning(
        self, core_route: Route, redact_on: None, fresh_secrets: None
    ) -> None:
        core_route.supervisor.running(options={}, schema=None)

        result = await read(core_route.client, slug=SLUG)

        assert result["addon"]["options"] == {}
        assert "warnings" not in result
