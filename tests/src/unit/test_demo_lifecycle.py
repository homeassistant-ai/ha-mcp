"""Regression tests for the public demo lifecycle."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from requests.exceptions import ReadTimeout

SCRIPT = Path(__file__).parents[2] / "lab-setup" / "setup-ha-mcp.sh"


@pytest.mark.parametrize(
    ("demo", "results", "fatal"),
    [
        (
            True,
            [
                ReadTimeout,
                ReadTimeout,
                None,
                ReadTimeout,
                ReadTimeout,
                KeyboardInterrupt,
            ],
            False,
        ),
        (True, [ReadTimeout] * 3, True),
        (False, [ReadTimeout], True),
    ],
)
def test_watchdog_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    demo: bool,
    results: list,
    fatal: bool,
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPT.parents[1]))
    import test_env_manager

    argv = ["test_env_manager.py", "--no-interactive"]
    if demo:
        (tmp_path / "manifest.json").write_text("{}")
        (tmp_path / "embedded_read_only.py").touch()
        monkeypatch.setenv("HA_TEST_PORT", "8123")
        argv.extend(["--demo-component", str(tmp_path)])
    monkeypatch.setattr(sys, "argv", argv)
    component = tmp_path if demo else None
    env = Mock(demo_component=component)
    factory = Mock(return_value=env)
    monkeypatch.setattr(test_env_manager, "HomeAssistantTestEnvironment", factory)
    wrapped = env.container.get_wrapped_container.return_value
    wrapped.status = "running"
    wrapped.reload.side_effect = results
    with patch("test_env_manager.time.sleep"):
        if fatal:
            with pytest.raises(SystemExit) as error:
                test_env_manager.main()
            assert error.value.code == 1
        else:
            test_env_manager.main()
    factory.assert_called_once_with(component)
    env.start_container.assert_called_once_with()
    env.stop_container.assert_called_once_with()
    assert wrapped.reload.call_count == len(results)


def test_cached_selection_preserves_rollback_and_tracks_image(tmp_path: Path) -> None:
    image = "ghcr.io/home-assistant/home-assistant:2026.12.1"
    for tag in ("v1.0.0", "v2.0.0", "v3.0.0"):
        tests = tmp_path / tag / "tests"
        tests.mkdir(parents=True)
        (tests / "test_constants.py").write_text(
            f'_DEFAULT_HA_TEST_IMAGE = "{image}"\n'
        )
    (tmp_path / "current").symlink_to("v1.0.0")
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n")
    docker.chmod(0o755)
    curl = tmp_path / "curl"
    for tag in ("v2.0.0", "v2.0.0", "v3.0.0"):
        curl.write_text(f"""#!/bin/sh\necho '{{"tag_name":"{tag}"}}'\n""")
        curl.chmod(0o755)
        release = tmp_path / tag
        launcher = release / "tests" / "test_env_manager.py"
        launcher.write_text("stale")
        subprocess.run(
            ["bash", SCRIPT.with_name("deploy-demo-release.sh"), tmp_path],
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
            timeout=10,
            check=True,
        )
        assert launcher.read_bytes() == (SCRIPT.parents[1] / launcher.name).read_bytes()
        rollback = tmp_path / "previous" / "tests" / launcher.name
        assert rollback.read_bytes() == launcher.read_bytes()
        assert (release / ".demo-image").read_text().strip() == image
        assert (tmp_path / "current").readlink() == Path(tag)
        assert (tmp_path / "previous").readlink() == Path("v1.0.0")
        assert (tmp_path / "restart-required").exists()


def test_checkout_precedes_release_selection() -> None:
    content = SCRIPT.read_text()
    assert content.index("git clone") < content.index("deploy-demo-release.sh")


def test_image_is_staged_before_switch() -> None:
    selector = SCRIPT.with_name("deploy-demo-release.sh").read_text()
    assert selector.index("docker pull") < selector.index('mv -Tf -- "$stage/current"')


def test_no_global_docker_prune() -> None:
    assert "docker image prune" not in SCRIPT.read_text()


def test_failed_upgrade_restores_previous_release(tmp_path: Path) -> None:
    for tag in ("v1.0.0", "v2.0.0"):
        (tmp_path / tag).mkdir()
    (tmp_path / "previous").symlink_to("v1.0.0")
    (tmp_path / "current").symlink_to("v2.0.0")
    (tmp_path / ".starting").write_text(str(tmp_path / "v2.0.0"))
    marker = tmp_path / "restart-required"
    marker.touch()
    for result, expected in [("success", "v2.0.0"), ("exit-code", "v1.0.0")]:
        subprocess.run(
            ["bash", SCRIPT.with_name("demo-maintenance.sh"), "recover", tmp_path],
            env={**os.environ, "SERVICE_RESULT": result},
            check=True,
        )
        assert (tmp_path / "current").readlink() == Path(expected)
    assert not marker.exists()


def test_ready_prunes_only_recorded_obsolete_releases(tmp_path: Path) -> None:
    repo = "ghcr.io/home-assistant/home-assistant"
    for tag in ("v1.0.0", "v2.0.0", "v3.0.0", "v4.0.0"):
        release = tmp_path / tag
        release.mkdir()
        (release / ".demo-image").write_text(f"{repo}:{tag[1:]}\n")
    (tmp_path / "v0.0.0").mkdir()  # Unmanaged, even though the name matches.
    (tmp_path / "current").symlink_to("v3.0.0")
    (tmp_path / "previous").symlink_to("v2.0.0")
    (tmp_path / "v4.0.0" / ".demo-image").write_text(f"{repo}:2.0.0\n")
    (tmp_path / ".starting").write_text(str(tmp_path / "v3.0.0"))
    (tmp_path / "restart-required").touch()
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'echo "$@" >> "$LOG"\n'
        f'if [ "$1" = inspect ]; then echo {repo}:3.0.0; fi\n'
    )
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/sh\necho '{"serverInfo":{}}'\n""")
    for command in (curl, docker):
        command.chmod(0o755)
    log = tmp_path / "log"
    subprocess.run(
        ["bash", SCRIPT.with_name("demo-maintenance.sh"), "ready", tmp_path],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HA_TEST_PORT": "8123",
            "LOG": str(log),
        },
        timeout=10,
        check=True,
    )
    assert not (tmp_path / "restart-required").exists()
    assert not (tmp_path / "v1.0.0").exists()
    assert not (tmp_path / "v4.0.0").exists()
    for tag in ("v0.0.0", "v2.0.0", "v3.0.0"):
        assert (tmp_path / tag).is_dir()
    removed = [line for line in log.read_text().splitlines() if "image rm" in line]
    assert removed == [f"image rm {repo}:1.0.0"]


def test_old_start_cannot_roll_back_new_selection(tmp_path: Path) -> None:
    (tmp_path / "v1.0.0").mkdir()
    (tmp_path / "v2.0.0").mkdir()
    (tmp_path / "previous").symlink_to("v1.0.0")
    (tmp_path / "current").symlink_to("v2.0.0")
    (tmp_path / ".starting").write_text(str(tmp_path / "v1.0.0"))
    (tmp_path / "restart-required").touch()
    subprocess.run(
        ["bash", SCRIPT.with_name("demo-maintenance.sh"), "recover", tmp_path],
        env={**os.environ, "SERVICE_RESULT": "exit-code"},
        check=True,
    )
    assert (tmp_path / "current").readlink() == Path("v2.0.0")
    assert (tmp_path / "restart-required").exists()
