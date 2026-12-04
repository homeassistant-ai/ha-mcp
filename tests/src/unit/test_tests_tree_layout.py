"""No test joins ``tests/`` where CI would ignore it.

CI runs four trees in full, so a directory added inside one of them is picked
up. Anywhere else, CI names single files or does not look at all.
"""

import ast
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
    "tests/matter_device",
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
