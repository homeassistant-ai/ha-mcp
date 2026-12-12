"""Regression tests for the public demo lifecycle."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[2] / "lab-setup" / "setup-ha-mcp.sh"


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
