"""Unit tests for configuration handling."""

import json
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("token", ["demo", "DEMO"])
def test_retired_demo_token_requires_new_credentials(token: str) -> None:
    from ha_mcp.config import Settings

    with pytest.raises(
        ValueError, match="Set HOMEASSISTANT_URL and HOMEASSISTANT_TOKEN"
    ):
        Settings(
            _env_file=None,
            HOMEASSISTANT_URL="http://localhost:8123",
            HOMEASSISTANT_TOKEN=token,
        )


def test_tool_security_policies_disabled_by_default():
    """enable_tool_security_policies defaults to False (opt-in for #966)."""
    from ha_mcp.config import Settings

    assert Settings().enable_tool_security_policies is False


def test_history_query_guardrails_disabled_by_default():
    """Recorder workload budgets preserve existing behavior unless opted in."""
    from ha_mcp.config import Settings

    assert Settings().enable_history_query_guardrails is False


@pytest.mark.parametrize(("env_value", "expected"), [("true", True), ("false", False)])
def test_history_query_guardrails_env_var(env_value, expected):
    from ha_mcp.config import Settings

    settings = Settings(
        _env_file=None,
        HAMCP_ENABLE_HISTORY_QUERY_GUARDRAILS=env_value,
    )
    assert settings.enable_history_query_guardrails is expected


def test_enable_mandatory_bps_default_on():
    """ENABLE_MANDATORY_BPS defaults to True — feature is on unless the
    operator explicitly disables (issue #1182 master switch)."""
    from ha_mcp.config import Settings

    assert Settings().enable_mandatory_bps is True


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        ("true", True),
        ("True", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("False", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ],
)
def test_enable_mandatory_bps_env_var_coercion_accepted(env_value, expected):
    """Pydantic accepts the documented boolean strings (case-insensitive)."""
    from ha_mcp.config import Settings

    settings = Settings(
        _env_file=None,
        ENABLE_MANDATORY_BPS=env_value,
    )
    assert settings.enable_mandatory_bps is expected


@pytest.mark.parametrize("env_value", ["garbage", "disable", "off please", ""])
def test_enable_mandatory_bps_env_var_coercion_rejected(env_value):
    """Pydantic rejects non-boolean strings with ValidationError, surfacing
    a clear startup-time error instead of silently coercing."""
    import pydantic

    from ha_mcp.config import Settings

    with pytest.raises(pydantic.ValidationError):
        Settings(
            _env_file=None,
            ENABLE_MANDATORY_BPS=env_value,
        )


def test_enable_strict_mandatory_bps_default_on():
    """ENABLE_STRICT_MANDATORY_BPS defaults to True — strict mode is active
    whenever the parent enable_mandatory_bps is on (issue #1779)."""
    from ha_mcp.config import Settings

    assert Settings().enable_strict_mandatory_bps is True


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        ("true", True),
        ("True", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("False", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ],
)
def test_enable_strict_mandatory_bps_env_var_coercion_accepted(env_value, expected):
    """Pydantic accepts the documented boolean strings (case-insensitive)."""
    from ha_mcp.config import Settings

    settings = Settings(
        _env_file=None,
        ENABLE_STRICT_MANDATORY_BPS=env_value,
    )
    assert settings.enable_strict_mandatory_bps is expected


@pytest.mark.parametrize("env_value", ["garbage", "disable", "off please", ""])
def test_enable_strict_mandatory_bps_env_var_coercion_rejected(env_value):
    """Pydantic rejects non-boolean strings with ValidationError, surfacing
    a clear startup-time error instead of silently coercing."""
    import pydantic

    from ha_mcp.config import Settings

    with pytest.raises(pydantic.ValidationError):
        Settings(
            _env_file=None,
            ENABLE_STRICT_MANDATORY_BPS=env_value,
        )


def test_settings_ignores_an_env_file_in_the_working_directory(tmp_path, monkeypatch):
    """The project ``.env`` is the only one read — never the cwd's.

    ``model_config``'s ``env_file`` is a second dotenv read, independent of the
    ``load_dotenv`` at import. Left relative it resolves against the process's
    working directory, so launching the server from a directory holding an
    unrelated ``.env`` silently supplied values for any matching field name
    (``timeout``, ``debug``, ``log_level`` … are common in other projects'
    files), and ``HAMCP_ENV_FILE`` could not override it.
    """
    (tmp_path / ".env").write_text("HOMEASSISTANT_URL=http://from-cwd:8123\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HOMEASSISTANT_URL", raising=False)

    from ha_mcp.config import Settings

    assert Settings().homeassistant_url != "http://from-cwd:8123"


def test_read_only_mode_disabled_by_default():
    """read_only_mode defaults to False (opt-in safety toggle, #1569)."""
    from ha_mcp.config import Settings

    assert Settings().read_only_mode is False


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        (" true ", True),
        (" TRUE ", True),
        (" 1 ", True),
        (" yes ", True),
        (" on ", True),
        (" false ", False),
        (" 0 ", False),
        (" no ", False),
        (" off ", False),
    ],
)
def test_server_and_switch_accept_the_same_read_only_boolean_spellings(
    env_value, expected, isolated_data_dir
):
    """The server and embedded switch share one whitespace-tolerant parser."""
    from custom_components.ha_mcp_tools.embedded_read_only import read_only_mode
    from ha_mcp.config import Settings

    server_value = Settings(
        _env_file=None,
        READ_ONLY_MODE=env_value,
    ).read_only_mode
    switch_value = read_only_mode(isolated_data_dir, {"READ_ONLY_MODE": env_value})

    assert server_value is switch_value is expected


@pytest.mark.parametrize("env_value", ["garbage", "enable", ""])
def test_read_only_mode_env_var_coercion_rejected(env_value):
    """READ_ONLY_MODE rejects non-boolean strings at startup."""
    import pydantic

    from ha_mcp.config import Settings

    with pytest.raises(pydantic.ValidationError):
        Settings(
            _env_file=None,
            READ_ONLY_MODE=env_value,
        )


@pytest.mark.slow
class TestConfigErrorHandling:
    """Test configuration error handling and user-friendly messages."""

    @pytest.fixture
    def child_env(self, tmp_path):
        """Child-process env for half of the isolation from a developer ``.env``.

        Dropping the credential vars from the child environment is not enough
        on a machine with the documented local ``.env``: the subprocess would
        start up fine and never print the message under test. There are two
        independent readers of that file and each needs its own mitigation.

        This fixture handles the first: ``ha_mcp.config`` runs ``load_dotenv``
        on ``<project_root>/.env`` by absolute path at import. Only an
        ``HAMCP_ENV_FILE`` that *exists* wins over it — a path that does not
        exist falls straight back to ``.env``, so an empty file is the lever.

        The second is ``Settings.model_config``'s ``env_file=".env"``, which
        pydantic-settings resolves against the child's **cwd** and which
        ``HAMCP_ENV_FILE`` cannot reach. Every test here therefore also passes
        ``cwd=tmp_path``. Both are required; neither alone isolates the child.
        """
        empty_env_file = tmp_path / "empty.env"
        empty_env_file.write_text("")
        env = os.environ.copy()
        env["HAMCP_ENV_FILE"] = str(empty_env_file)
        return env

    def test_missing_env_vars_shows_friendly_message(self, child_env, tmp_path):
        """When HOMEASSISTANT_URL and TOKEN are missing, show friendly error."""
        # Run ha-mcp without any env vars set
        env = child_env
        # Remove any HA env vars that might be set
        env.pop("HOMEASSISTANT_URL", None)
        env.pop("HOMEASSISTANT_TOKEN", None)

        result = subprocess.run(
            [sys.executable, "-m", "ha_mcp"],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

        # Should exit with error code
        assert result.returncode != 0

        # Should show friendly message, not raw stacktrace
        stderr = result.stderr
        assert "Configuration Error" in stderr
        # The two-space-dash prefix is the dynamic "what is actually missing"
        # list. The static body of the banner names both variables regardless
        # of which one is missing, so a bare name match proves nothing.
        assert "  - HOMEASSISTANT_URL" in stderr
        assert "  - HOMEASSISTANT_TOKEN" in stderr
        assert "Long-Lived Access Tokens" in stderr
        assert "github.com/homeassistant-ai/ha-mcp" in stderr

        # Should NOT show raw pydantic validation error
        assert "pydantic_core._pydantic_core.ValidationError" not in stderr
        assert "Field required [type=missing" not in stderr

    def test_missing_only_url_shows_that_var(self, child_env, tmp_path):
        """When only HOMEASSISTANT_URL is missing, show that in message."""
        env = child_env
        env.pop("HOMEASSISTANT_URL", None)
        env["HOMEASSISTANT_TOKEN"] = "test_token_value"

        result = subprocess.run(
            [sys.executable, "-m", "ha_mcp"],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode != 0
        # Match the dynamic missing-list entry, and require the variable that
        # IS set to be absent from it — the static banner body names both.
        assert "  - HOMEASSISTANT_URL" in result.stderr
        assert "  - HOMEASSISTANT_TOKEN" not in result.stderr

    def test_missing_only_token_shows_that_var(self, child_env, tmp_path):
        """When only HOMEASSISTANT_TOKEN is missing, show that in message."""
        env = child_env
        env.pop("HOMEASSISTANT_TOKEN", None)
        env["HOMEASSISTANT_URL"] = "http://test.local:8123"

        result = subprocess.run(
            [sys.executable, "-m", "ha_mcp"],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode != 0
        # Match the dynamic missing-list entry, and require the variable that
        # IS set to be absent from it — the static banner body names both.
        assert "  - HOMEASSISTANT_TOKEN" in result.stderr
        assert "  - HOMEASSISTANT_URL" not in result.stderr

    def test_no_env_file_warning_removed(self, child_env, tmp_path):
        """No warning should be shown when .env file is missing."""
        env = child_env
        env.pop("HOMEASSISTANT_URL", None)
        env.pop("HOMEASSISTANT_TOKEN", None)

        result = subprocess.run(
            [sys.executable, "-m", "ha_mcp"],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

        # Liveness anchor: the run has to reach the credential check and fail
        # there. Without this, a startup crash (import error, packaging break)
        # never prints the warning either and passes the assertion below. The
        # two-space-dash entries are the dynamic missing-vars list, which no
        # other startup banner emits.
        assert result.returncode != 0
        assert "Configuration Error" in result.stderr
        assert "  - HOMEASSISTANT_URL" in result.stderr
        assert "  - HOMEASSISTANT_TOKEN" in result.stderr

        # Should NOT contain the old noisy warning
        combined_output = result.stdout + result.stderr
        assert "[ENV] WARNING: No environment file found" not in combined_output

    def test_smoke_test_still_works(self, child_env, tmp_path):
        """Smoke test should work with dummy credentials."""
        # Smoke test sets its own dummy credentials
        env = child_env

        result = subprocess.run(
            [sys.executable, "-m", "ha_mcp", "--smoke-test"],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0
        assert "SMOKE TEST PASSED" in result.stdout


def test_enable_beta_features_default_false(monkeypatch) -> None:
    """Master beta toggle is opt-in. Without env var or override file,
    Settings.enable_beta_features stays False (matches existing beta
    sub-flag defaults)."""
    monkeypatch.delenv("ENABLE_BETA_FEATURES", raising=False)
    from ha_mcp.config import Settings

    s = Settings()
    assert s.enable_beta_features is False


@pytest.fixture
def isolated_data_dir(tmp_path, monkeypatch):
    """Point ``get_data_dir`` at a tmp dir so override-file tests don't
    bleed across cases.

    ``get_data_dir`` is ``@lru_cache(maxsize=1)`` — without clearing
    the cache, the first test bakes in whichever tmp_path the runner
    saw and every subsequent test reads from a stale path. Clear the
    cache both before AND after the test.
    """
    from ha_mcp.utils.data_paths import get_data_dir

    get_data_dir.cache_clear()
    monkeypatch.setenv("HA_MCP_CONFIG_DIR", str(tmp_path))
    yield tmp_path
    get_data_dir.cache_clear()


def _clear_all_feature_envs(monkeypatch):
    """Delete every env var that any FEATURE_FLAG_FIELDS or
    ADVANCED_SETTINGS_FIELDS entry might read — guards against runner-
    level env leaks."""
    from ha_mcp.config import ADVANCED_SETTINGS_FIELDS, FEATURE_FLAG_FIELDS

    for _fname, ename, _ftype in FEATURE_FLAG_FIELDS:
        monkeypatch.delenv(ename, raising=False)
    for _fname, ename, *_ in ADVANCED_SETTINGS_FIELDS:
        monkeypatch.delenv(ename, raising=False)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)


def test_lowercase_read_only_env_wins_over_the_override_file(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.setenv("read_only_mode", "true")
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"read_only_mode": False})
    )

    from ha_mcp.config import (
        get_feature_flag_origin,
        get_global_settings,
        reset_global_settings,
    )

    reset_global_settings()
    assert get_global_settings().read_only_mode is True
    assert get_feature_flag_origin("READ_ONLY_MODE") == "env"


def test_lowercase_advanced_env_wins_over_the_override_file(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.setenv("log_level", "ERROR")
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"log_level": "DEBUG"})
    )

    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    assert get_global_settings().log_level == "ERROR"


def test_master_off_forces_beta_subflags_false_even_with_file_overrides(
    isolated_data_dir, monkeypatch
) -> None:
    """beta-master OFF + file override saying yaml=True → yaml is forced
    False at runtime. This is the key master-gate contract."""
    _clear_all_feature_envs(monkeypatch)

    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps(
            {
                "enable_beta_features": False,
                "enable_yaml_config_editing": True,
                "enable_filesystem_tools": True,
            }
        )
    )

    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()

    assert s.enable_beta_features is False
    assert s.enable_yaml_config_editing is False
    assert s.enable_filesystem_tools is False


def test_master_on_allows_beta_subflag_file_overrides(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)

    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps(
            {
                "enable_beta_features": True,
                "enable_yaml_config_editing": True,
            }
        )
    )

    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()

    assert s.enable_beta_features is True
    assert s.enable_yaml_config_editing is True
    # Sub-flags not in the file stay at their default.
    assert s.enable_filesystem_tools is False


def test_master_env_var_off_overrides_subflag_env_var(
    isolated_data_dir, monkeypatch
) -> None:
    """ENABLE_YAML_CONFIG_EDITING=true alone is not enough — without
    ENABLE_BETA_FEATURES=true the master gate forces yaml false."""
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.delenv("ENABLE_BETA_FEATURES", raising=False)
    monkeypatch.setenv("ENABLE_YAML_CONFIG_EDITING", "true")

    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()

    assert s.enable_beta_features is False
    assert s.enable_yaml_config_editing is False


def test_master_in_addon_mode_reads_override_file(
    isolated_data_dir, monkeypatch
) -> None:
    """Addon mode normally ignores feature_flags.json (start.py owns env
    vars from config.yaml). For the new beta fields, the file IS the
    source of truth — they're not in any addon's config.yaml schema."""
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "fake-token-for-test")

    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps(
            {
                "enable_beta_features": True,
                "enable_yaml_config_editing": True,
                # Non-beta field that should NOT be read in addon mode.
                "enable_tool_search": True,
            }
        )
    )

    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()

    assert s.enable_beta_features is True
    assert s.enable_yaml_config_editing is True
    # enable_tool_search is in FEATURE_FLAG_FIELDS but NOT in
    # BETA_FEATURE_FIELDS — addon mode still ignores it.
    assert s.enable_tool_search is False


def test_yaml_packages_subflags_read_from_override_file_in_addon_mode(
    isolated_data_dir, monkeypatch
) -> None:
    """Regression: the per-key yaml-packages sub-flags must be in
    BETA_FEATURE_FIELDS so the addon-mode override path applies them.

    They are NOT in any STABLE add-on config.yaml schema, so the web-UI
    toggle (→ feature_flags.json) is the only way to set them on the
    stable add-on. If they were treated as non-beta, the addon-mode
    short-circuit would skip the file and the toggle would be dead on
    stable (reachable only via the dev add-on). This pins the fix."""
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "fake-token-for-test")

    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps(
            {
                "enable_beta_features": True,
                "enable_yaml_config_editing": True,
                "enable_yaml_packages_automation": True,
                "enable_yaml_packages_script": True,
            }
        )
    )

    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()

    assert s.enable_yaml_config_editing is True
    # Applied from the override file even in addon mode (the fix).
    assert s.enable_yaml_packages_automation is True
    assert s.enable_yaml_packages_script is True
    # Not in the file → stays at its default.
    assert s.enable_yaml_packages_scene is False


def test_yaml_packages_subflags_forced_off_when_master_off(
    isolated_data_dir, monkeypatch
) -> None:
    """The master gate force-clears the per-key sub-flags too: even with
    the parent + sub-flags True in the file, a False master wins."""
    _clear_all_feature_envs(monkeypatch)

    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps(
            {
                "enable_beta_features": False,
                "enable_yaml_config_editing": True,
                "enable_yaml_packages_automation": True,
            }
        )
    )

    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()

    assert s.enable_beta_features is False
    assert s.enable_yaml_config_editing is False
    assert s.enable_yaml_packages_automation is False


def test_get_feature_flag_origin_beta_in_addon_mode_returns_file(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "fake")

    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"enable_yaml_config_editing": True})
    )

    from ha_mcp.config import get_feature_flag_origin

    assert get_feature_flag_origin("ENABLE_YAML_CONFIG_EDITING") == "file"
    # Non-beta field still returns "addon" in addon mode.
    assert get_feature_flag_origin("ENABLE_TOOL_SEARCH") == "addon"


def test_get_feature_flag_origin_beta_master_default_in_addon(monkeypatch) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "fake")

    from ha_mcp.config import get_feature_flag_origin

    assert get_feature_flag_origin("ENABLE_BETA_FEATURES") == "default"


def test_get_feature_flag_origin_beta_master_env_set_in_addon_returns_addon(
    monkeypatch,
) -> None:
    """F.38 — dev addon path. start.py wrote ENABLE_BETA_FEATURES from
    /data/options.json (key is present in dev schema). The env-var-set
    + in-addon signal tells the web UI this is Supervisor-managed.
    """
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "fake")
    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")

    from ha_mcp.config import get_feature_flag_origin

    assert get_feature_flag_origin("ENABLE_BETA_FEATURES") == "addon"


def test_get_feature_flag_origin_beta_master_env_set_standalone_returns_env(
    monkeypatch,
) -> None:
    """F.38 — standalone path. No SUPERVISOR_TOKEN, env var explicitly
    set (e.g. via docker -e or .env). Returns env-locked so the web UI
    surfaces "unset env var to edit here" copy."""
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")

    from ha_mcp.config import get_feature_flag_origin

    assert get_feature_flag_origin("ENABLE_BETA_FEATURES") == "env"


def test_get_feature_flag_origin_beta_master_file_override_in_addon(
    isolated_data_dir, monkeypatch
) -> None:
    """F.38 — stable addon path. Master not in stable schema, so
    start.py doesn't write the env var. With SUPERVISOR_TOKEN set but
    env unset, an override file value should win → origin='file'.
    """
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "fake")
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"enable_beta_features": True})
    )

    from ha_mcp.config import get_feature_flag_origin

    assert get_feature_flag_origin("ENABLE_BETA_FEATURES") == "file"


def test_advanced_override_applies_int_field(isolated_data_dir, monkeypatch) -> None:
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(json.dumps({"timeout": 90}))
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    assert get_global_settings().timeout == 90


def test_advanced_override_applies_str_field_with_choices(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"log_level": "DEBUG"})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    assert get_global_settings().log_level == "DEBUG"


def test_advanced_override_applies_float_field(isolated_data_dir, monkeypatch) -> None:
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"code_mode_max_duration": 60.0})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    # enable_beta_features is False default, but code_mode_max_duration
    # isn't a beta sub-flag (it's a numeric tuning param), so it
    # applies regardless.
    assert get_global_settings().code_mode_max_duration == 60.0


def test_advanced_override_skips_display_only_fields(
    isolated_data_dir, monkeypatch
) -> None:
    """Display-only fields (editable=False) MUST NOT be applied — guards
    against UI bug / hand-edited override file that bypasses chicken-
    and-egg safety check."""
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"homeassistant_url": "http://attacker"})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    assert get_global_settings().homeassistant_url != "http://attacker"


def test_advanced_override_rejects_out_of_bounds_int(
    isolated_data_dir, monkeypatch, caplog
) -> None:
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(json.dumps({"timeout": -5}))
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    # Out-of-bounds value silently ignored, field stays at default (30).
    assert get_global_settings().timeout == 30


def test_advanced_override_rejects_invalid_choice(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"log_level": "BANANAS"})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    # Invalid choice silently ignored, log_level stays at default (INFO).
    assert get_global_settings().log_level == "INFO"


def test_advanced_override_str_field_with_null_byte_rejected(
    isolated_data_dir, monkeypatch
) -> None:
    """str-typed advanced fields with embedded null bytes are rejected
    (defensive guard against filesystem-API confusion)."""
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"mcp_server_name": "foo\x00bar"})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()
    # Null-byte value silently ignored, field stays at default ("ha-mcp").
    assert s.mcp_server_name == "ha-mcp"


# Backward-compat tests — file from older version.


def test_old_override_file_with_subflag_no_master_force_false(
    isolated_data_dir, monkeypatch
) -> None:
    """User upgrades from pre-master ha-mcp; their feature_flags.json has
    enable_lite_docstrings=true. After upgrade, master defaults False
    and the sub-flag is gated off at runtime."""
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"enable_lite_docstrings": True})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()
    assert s.enable_beta_features is False
    assert s.enable_lite_docstrings is False  # forced off by master


def test_old_override_file_unknown_keys_ignored(isolated_data_dir, monkeypatch) -> None:
    """An override file from a future version with unknown keys must
    NOT crash Settings construction."""
    _clear_all_feature_envs(monkeypatch)
    (isolated_data_dir / "feature_flags.json").write_text(
        json.dumps({"future_flag_v99": True, "enable_beta_features": True})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()
    assert s.enable_beta_features is True


# Backup-override new fields — coverage gaps caught by review.


def test_backup_override_dir_rejects_null_byte(isolated_data_dir, monkeypatch) -> None:
    """auto_backup_dir is a str field; values containing null bytes
    are rejected at apply time (defensive guard against filesystem
    confusion)."""
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.delenv("HAMCP_BACKUP_DIR", raising=False)
    (isolated_data_dir / "backup_settings.json").write_text(
        json.dumps({"auto_backup_dir": "/tmp/evil\x00bar"})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()
    assert s.auto_backup_dir == ""  # default — null-byte value silently dropped


def test_backup_override_lookahead_rejects_out_of_range(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.delenv("HAMCP_AUTO_BACKUP_CALENDAR_LOOKAHEAD_DAYS", raising=False)
    (isolated_data_dir / "backup_settings.json").write_text(
        json.dumps({"auto_backup_calendar_lookahead_days": 9999})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    s = get_global_settings()
    assert s.auto_backup_calendar_lookahead_days == 7  # field default


def test_backup_override_lookahead_accepts_in_range(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.delenv("HAMCP_AUTO_BACKUP_CALENDAR_LOOKAHEAD_DAYS", raising=False)
    (isolated_data_dir / "backup_settings.json").write_text(
        json.dumps({"auto_backup_calendar_lookahead_days": 30})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    assert get_global_settings().auto_backup_calendar_lookahead_days == 30


# snapshot-delete gating (#1861) — default-off, env/override-file/bounds coverage.


def test_enable_snapshot_delete_default_false() -> None:
    from ha_mcp.config import Settings

    assert Settings().enable_snapshot_delete is False


def test_snapshot_delete_min_age_days_default_seven() -> None:
    from ha_mcp.config import Settings

    assert Settings().snapshot_delete_min_age_days == 7


def test_enable_snapshot_delete_env_var_true(monkeypatch) -> None:
    from ha_mcp.config import Settings

    monkeypatch.setenv("ENABLE_SNAPSHOT_DELETE", "true")
    settings = Settings(_env_file=None)
    assert settings.enable_snapshot_delete is True


def test_snapshot_delete_min_age_days_env_var(monkeypatch) -> None:
    from ha_mcp.config import Settings

    monkeypatch.setenv("SNAPSHOT_DELETE_MIN_AGE_DAYS", "14")
    settings = Settings(_env_file=None)
    assert settings.snapshot_delete_min_age_days == 14


def test_snapshot_delete_min_age_days_zero_disables_floor(monkeypatch) -> None:
    """0 is a valid, in-range value (the age floor is opt-out per #1861
    design: min_age_days=0 disables the age guard)."""
    from ha_mcp.config import Settings

    monkeypatch.setenv("SNAPSHOT_DELETE_MIN_AGE_DAYS", "0")
    settings = Settings(_env_file=None)
    assert settings.snapshot_delete_min_age_days == 0


def test_snapshot_delete_min_age_days_rejects_out_of_range(monkeypatch) -> None:
    import pydantic

    from ha_mcp.config import Settings

    monkeypatch.setenv("SNAPSHOT_DELETE_MIN_AGE_DAYS", "9999")
    with pytest.raises(pydantic.ValidationError):
        Settings(_env_file=None)


def test_backup_override_enable_snapshot_delete_accepts_bool(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.delenv("ENABLE_SNAPSHOT_DELETE", raising=False)
    (isolated_data_dir / "backup_settings.json").write_text(
        json.dumps({"enable_snapshot_delete": True})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    assert get_global_settings().enable_snapshot_delete is True


def test_backup_override_min_age_days_rejects_out_of_range(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.delenv("SNAPSHOT_DELETE_MIN_AGE_DAYS", raising=False)
    (isolated_data_dir / "backup_settings.json").write_text(
        json.dumps({"snapshot_delete_min_age_days": 9999})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    assert get_global_settings().snapshot_delete_min_age_days == 7  # field default


def test_backup_override_min_age_days_accepts_in_range(
    isolated_data_dir, monkeypatch
) -> None:
    _clear_all_feature_envs(monkeypatch)
    monkeypatch.delenv("SNAPSHOT_DELETE_MIN_AGE_DAYS", raising=False)
    (isolated_data_dir / "backup_settings.json").write_text(
        json.dumps({"snapshot_delete_min_age_days": 30})
    )
    from ha_mcp.config import get_global_settings, reset_global_settings

    reset_global_settings()
    assert get_global_settings().snapshot_delete_min_age_days == 30


@pytest.mark.parametrize(
    ("env", "value", "field", "default"),
    [
        ("HA_TIMEOUT", "900", "timeout", 30),
        ("ENVIRONMENT", "staging", "environment", "development"),
    ],
    ids=["outside the range", "not one of the choices"],
)
def test_bad_lenient_env_value_warns_and_keeps_the_default(
    env: str, value: str, field: str, default: object, caplog
) -> None:
    """An env value the web UI would refuse must not stop the server either:
    the setting keeps its default and the log says which value was ignored."""
    from ha_mcp.config import Settings

    with caplog.at_level("WARNING", logger="ha_mcp.config_settings"):
        settings = Settings(_env_file=None, **{env: value})  # type: ignore[arg-type]

    assert getattr(settings, field) == default
    assert f"{field}={value!r}" in caplog.text


def test_unknown_log_level_fails_at_startup() -> None:
    """A log level the logging module does not know would silently fall back
    to INFO when applied; startup must name the bad value instead."""
    import pydantic

    from ha_mcp.config import Settings

    with pytest.raises(pydantic.ValidationError, match="must be one of"):
        Settings(_env_file=None, LOG_LEVEL="verbose")
