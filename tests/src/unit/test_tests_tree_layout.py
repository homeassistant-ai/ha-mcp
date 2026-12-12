"""No test joins ``tests/`` where CI or the commit hook would miss it.

CI runs four trees in full, so a directory added inside one of them is picked
up. Anywhere else, CI names single files or does not look at all. Inside
``src/unit``, a test goes in the folder of its feature (tests/AGENTS.md,
"Where a Unit Test Goes").
"""

import ast
import re
import subprocess
from pathlib import Path

REPOSITORY = Path(__file__).parents[3]
# The trees a CI command runs recursively: `pytest tests/src/unit/`,
# `pytest tests/addon/`, `pytest src/e2e/` and `pytest tests/uat/`.
RUN_IN_FULL = ("tests/src/unit", "tests/src/e2e", "tests/addon", "tests/uat")
ELSEWHERE = {
    "tests",
    "tests/assets",
    "tests/assets/blueprints",
    "tests/haos_image_build",
    "tests/haos_image_build/screenshot_engine_mock",
    "tests/initial_test_state",
    "tests/initial_test_state/.storage",
    "tests/initial_test_state/blueprints",
    "tests/initial_test_state/blueprints/automation",
    "tests/initial_test_state/blueprints/automation/homeassistant",
    "tests/initial_test_state/blueprints/script",
    "tests/initial_test_state/blueprints/script/homeassistant",
    "tests/initial_test_state/custom_packages",
    "tests/initial_test_state/custom_packages/nested",
    "tests/initial_test_state/themes",
    "tests/initial_test_state/www",
    "tests/js",
    "tests/lab-setup",
    "tests/renovate",
    "tests/src",
    "tests/src/manual_stdio",  # frozen, see FROZEN_STDIO_TESTS
    "tests/test-env",
    "tests/test-env/src",
    "tests/test-env/src/hamcp_test_env",
    "tests/test_docker",
    "tests/zwave_mock",
}


def _tracked_files(directory: str) -> list[str]:
    files = subprocess.run(
        # CI's container runs as another uid than the checkout's owner, which
        # git refuses as dubious ownership.
        [
            "git",
            "-c",
            f"safe.directory={REPOSITORY}",
            "ls-files",
            "-z",
            "--",
            directory,
        ],
        cwd=REPOSITORY,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    return [path for path in files if path]


def _tracked_directories() -> set[str]:
    directories: set[str] = set()
    for path in _tracked_files("tests"):
        parts = path.split("/")[:-1]
        directories.update(
            "/".join(parts[:depth]) for depth in range(1, len(parts) + 1)
        )
    return directories


def test_no_new_directory_is_outside_what_ci_runs() -> None:
    """Tests in a directory no CI command covers never run and are never checked.

    Put a new directory inside a tree in RUN_IN_FULL; test code that drives Home
    Assistant Core goes in ``src/unit`` or ``addon``, which the real-Core checks
    scan. A directory that has to live elsewhere is added to ELSEWHERE in the
    change that creates it, together with the CI command that covers it.
    """
    outside = {
        directory
        for directory in _tracked_directories()
        if not any(
            directory == tree or directory.startswith(f"{tree}/")
            for tree in RUN_IN_FULL
        )
    }
    assert outside - ELSEWHERE == set()


# The Local stdio tests as they stood when Local stdio was deprecated, kept for
# reference: no PR job runs them and the real-Core checks do not scan them.
FROZEN_STDIO_DIR = "tests/src/manual_stdio"
FROZEN_STDIO_TESTS = {
    "__init__.py": 0,
    "_graceful_shutdown_core.py": 0,
    "_stdio_sidecar_core.py": 0,
    "conftest.py": 0,
    "test_astro_setup_js_behavior.py": 3,
    "test_astro_setup_wizard_platforms.py": 4,
    "test_auto_backup_e2e_isolation.py": 2,
    "test_bug_report_templates.py": 2,
    "test_docker_build.py": 1,
    "test_graceful_shutdown.py": 11,
    "test_mcp_client_host.py": 14,
    "test_overview_system_info.py": 3,
    "test_report_issue_environment.py": 1,
    "test_schema_handlers.py": 2,
    "test_settings_ui_advanced.py": 1,
    "test_settings_ui_app_options.py": 1,
    "test_settings_ui_fs_custom_paths.py": 1,
    "test_settings_ui_handler_selection.py": 2,
    "test_settings_ui_js_behavior.py": 2,
    "test_settings_ui_routes.py": 1,
    "test_settings_ui_sidecar_policy.py": 5,
    "test_settings_ui_tools_api.py": 1,
    "test_settings_ui_transfer_routes.py": 1,
    "test_sidecar_pin_port.py": 6,
    "test_stdio_shutdown_abort.py": 5,
    "test_stdio_sidecar_disable.py": 3,
    "test_stdio_sidecar_replace.py": 22,
    "test_stdio_sidecar_serve.py": 28,
    "test_stdio_sidecar_settings_handlers.py": 10,
    "test_stdio_sidecar_spawn.py": 22,
}


def _test_function_count(path: Path) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return sum(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test")
        for node in ast.walk(tree)
    )


def test_no_test_is_added_to_the_frozen_local_stdio_folder() -> None:
    """A test added to the frozen Local stdio folder is never run or checked.

    Put a new test in ``src/unit`` instead. Removing a file or a test from the
    folder is fine; lower its entry or drop it here in the same change.
    """
    found = {
        Path(path).name: _test_function_count(REPOSITORY / path)
        for path in _tracked_files(FROZEN_STDIO_DIR)
        if path.endswith(".py")
    }
    assert set(found) <= set(FROZEN_STDIO_TESTS), "new file in the frozen folder"
    grown = {
        name: count for name, count in found.items() if count > FROZEN_STDIO_TESTS[name]
    }
    assert grown == {}, "new test in the frozen folder"


UNIT_DIR = "tests/src/unit"
# A test whose file name starts with one of these belongs in the folder. The
# folders and what they hold are listed in tests/AGENTS.md ("Where a Unit Test
# Goes").
FOLDER_PREFIXES = {
    "apps": (
        "test_addon_connection_hints",
        "test_supervisor_write_no_answer",
        "test_tools_addons_",
    ),
    "automation": (
        "test_automation_",
        "test_blueprint_",
        "test_component_automation_",
        "test_ha_manage_blueprints_",
        "test_take_control_of_blueprint",
        "test_tools_config_automations",
        "test_tools_config_scene",
        "test_tools_config_script",
        "test_tools_traces",
    ),
    "backup": ("test_backup_", "test_auto_backup_", "test_entity_backup"),
    "dashboard": ("test_dashboard_", "test_card_", "test_custom_card_"),
    "e2e_harness": (
        "test_doomed_run",
        "test_e2e_",
        "test_haos_",
        "test_llm_api_probe",
        "test_logger_seed",
        "test_marketplace_token_injection",
        "test_recorder_seed",
        "test_streamable_http_parser",
    ),
    "embedded": (
        "test_config_embedded_",
        "test_dependency_diagnostics",
        "test_embedded_",
        "test_ha_restart_embedded",
        "test_loopback_url",
        "test_server_access_switch",
        "test_server_credentials",
        "test_version_embedded",
    ),
    "files": (
        "test_caller_token_",
        "test_custom_component_deny_",
        "test_custom_component_file",
        "test_custom_component_package_",
        "test_custom_component_path_",
        "test_custom_component_read_",
        "test_custom_component_volume_",
        "test_filesystem_",
        "test_ha_write_file_",
        "test_tools_entry_",
        "test_tools_filesystem",
        "test_yaml_config_",
        "test_yaml_edit_",
        "test_yaml_find_",
        "test_yaml_read_",
        "test_yaml_reload_",
        "test_yaml_roundtrip",
        "test_yaml_rt_",
        "test_yaml_themes",
        "test_yaml_whole_file_",
    ),
    "helpers": ("test_helper_", "test_remove_helper"),
    "history": (
        "test_component_recorder_",
        "test_history_",
        "test_recorder_native_",
        "test_recorder_review_",
        "test_statistic_types_",
        "test_statistics_units",
        "test_tools_history",
    ),
    "integrations": (
        "test_component_integration_",
        "test_flow_step_",
        "test_integration_",
        "test_options_restore_",
        "test_rest_client_get_config_entry",
        "test_tools_integrations_",
    ),
    "oauth": (
        "test_component_oauth_",
        "test_consent_form_",
        "test_iss_stamp",
        "test_oauth_",
        "test_oidc_",
        "test_readonly_oauth_",
    ),
    "radio": ("test_radio_",),
    "redaction": ("test_redaction",),
    "registry": (
        "test_device_",
        "test_entity_registry_",
        "test_ha_get_entity_",
        "test_label_area_",
        "test_label_set_",
        "test_remove_entity_",
        "test_tools_entities",
    ),
    "search": (
        "test_component_search_schema",
        "test_component_ws_search_",
        "test_deep_search_",
        "test_ha_search_",
    ),
    "server": (
        "test_browser_landing",
        "test_graceful_shutdown",
        "test_healthz",
        "test_http_",
        "test_ipv6_lan_guard",
        "test_is_running_in_container",
        "test_listen_sockets",
        "test_log_settings_url",
        "test_mcp_client_context",
        "test_no_mcp_protocol_logging",
        "test_readonly_endpoint",
        "test_server_",
        "test_tool_catalog_endpoints",
        "test_transport_security",
        "test_warn_default_path_",
    ),
    "tool_search": (
        "test_categorized_",
        "test_ha_search_tools",
        "test_llm_api_search",
        "test_search_compact_",
        "test_search_pinned_",
        "test_tool_search_",
    ),
    "webhook_proxy": ("test_webhook_proxy_",),
}
# A test of these names starts like the folder's tests but has another subject.
NOT_IN_FOLDER = {
    # The no-component route on an app or standalone server, not only embedded.
    "embedded": ("test_embedded_no_fallback",),
    # The settings page stays at the top level.
    "oauth": ("test_oidc_settings_ui",),
    # Tool search (ha_search_tools) is a different feature from ha_search.
    "search": ("test_ha_search_tools",),
    "server": (
        # The in-process server's, in embedded/.
        "test_server_access_switch",
        "test_server_credentials",
        # An ast-grep rule for tests, and the settings page's script.
        "test_server_answer_rule",
        "test_server_prefs_seed",
    ),
}
# A script named in a command, such as ["python", "scripts/x.py"]. Home
# Assistant's own scripts/ config folder holds YAML, so YAML is left out.
_SCRIPT_ARGUMENT = re.compile(r"^scripts/[\w./-]+\.(py|sh|mjs|js)$")
_ROOT_NAME = re.compile(r"ROOT|REPO", re.IGNORECASE)


def _unit_files() -> list[str]:
    return [path for path in _tracked_files(UNIT_DIR) if path.endswith(".py")]


def _top_level_unit_files() -> list[str]:
    return [path for path in _unit_files() if "/" not in path[len(UNIT_DIR) + 1 :]]


def test_a_test_named_for_a_feature_folder_is_in_it() -> None:
    """A feature's test left among the unsorted ones is missed by a search of
    the folder, and the behaviour gets tested twice.

    Move the file into the folder named in the message.
    """
    misplaced = {
        Path(path).name: folder
        for path in _top_level_unit_files()
        for folder, prefixes in FOLDER_PREFIXES.items()
        if Path(path).name.startswith(prefixes)
        and not Path(path).name.startswith(NOT_IN_FOLDER.get(folder, ()))
    }
    assert misplaced == {}


def _reaches_ci_files(source: str) -> list[str]:
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        )
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            # scripts.x, or a helper of the ci/ folder
            top = node.module.split(".")[0]
            if (node.level == 0 and top == "scripts") or (
                node.level >= 1 and top == "ci"
            ):
                found.append(f"from {'.' * node.level}{node.module} import")
        elif isinstance(node, ast.Import):
            found += [
                f"import {alias.name}"
                for alias in node.names
                if alias.name.split(".")[0] == "scripts"
            ]
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            # REPO_ROOT / ".github" / ..., REPO_ROOT / "scripts" / ...
            right = node.right
            if not (isinstance(right, ast.Constant) and isinstance(right.value, str)):
                continue
            left = node.left
            names_the_root = (
                isinstance(left, ast.Name | ast.Attribute)
                and _ROOT_NAME.search(ast.unparse(left))
            ) or (
                # Path(__file__).parents[3] / "scripts"
                isinstance(left, ast.Subscript)
                and isinstance(left.value, ast.Attribute)
                and left.value.attr == "parents"
            )
            if right.value.split("/")[0] == ".github" or (
                right.value.split("/")[0] == "scripts" and names_the_root
            ):
                found.append(ast.unparse(node))
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and _SCRIPT_ARGUMENT.match(node.value)
        ):
            found.append(repr(node.value))
    return found


def test_no_test_outside_ci_reaches_into_scripts_or_github() -> None:
    """A commit that changes only scripts/ or .github/ runs only
    tests/src/unit/ci/ in the commit hook, so a test of those files outside
    ci/ does not run there.

    Move the file into ci/, with any helper only it imports.
    """
    reaching = {
        Path(path).name: found
        for path in _unit_files()
        if not path.startswith(f"{UNIT_DIR}/ci/")
        and (
            found := _reaches_ci_files((REPOSITORY / path).read_text(encoding="utf-8"))
        )
    }
    assert reaching == {}
