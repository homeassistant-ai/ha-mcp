"""Guard the paired component/server release automation (#2427).

The mirror sync and the dev-version script only run after a merge, so PR CI
never executes them. These tests pin the workflow's ordering and run the
stamping script against a scratch copy of the component.
"""

from __future__ import annotations

import importlib.util
import json
import re
import runpy
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[4]
_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"
_MIRROR = _WORKFLOWS / "sync-integration-mirror.yml"
_RELEASE_ON_TAG = (
    _REPO_ROOT / ".github" / "integration-mirror-workflows" / "release-on-tag.yml"
)
_COMPONENT = _REPO_ROOT / "custom_components" / "ha_mcp_tools"
_STAMP = _REPO_ROOT / "scripts" / "stamp_component_version.py"
_DEV_VERSION = _REPO_ROOT / "scripts" / "dev_version.sh"


def _workflow(path: Path) -> dict[Any, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _sync_step_names() -> list[str]:
    return [step.get("name") for step in _workflow(_MIRROR)["jobs"]["sync"]["steps"]]


def test_embedded_wheel_uses_the_exact_configured_backend() -> None:
    with ZipFile(_COMPONENT / "bundle/server.whl") as wheel:
        metadata = next(
            path for path in wheel.namelist() if path.endswith(".dist-info/WHEEL")
        )
        generator = next(
            line
            for line in wheel.read(metadata).decode().splitlines()
            if line.startswith("Generator: uv ")
        )
    version = generator.removeprefix("Generator: uv ")
    build = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())["build-system"]
    assert f"uv_build=={version}" in build["requires"]


@pytest.mark.parametrize("failed", ["lock", "run"])
def test_release_build_propagates_an_unsuccessful_uv_step(
    tmp_path: Path, failed: str
) -> None:
    command = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())["tool"][
        "semantic_release"
    ]["build_command"]
    # Run PSR's shell command with an isolated PATH. The exit status must
    # survive the successful git add that follows the generators.
    for binary, body in {
        "pip": "exit 0",
        "uv": f'test "$1" != "{failed}"',
        "git": "exit 0",
    }.items():
        path = tmp_path / binary
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    result = subprocess.run(
        ["/bin/sh", "-c", command], env={"PATH": str(tmp_path)}, check=False
    )
    assert result.returncode != 0


class TestMirrorSyncShape:
    def test_both_tagging_legs_follow_their_publishing_workflow(self) -> None:
        # yaml reads the bare `on` key as True.
        triggers = _workflow(_MIRROR)[True]
        assert triggers["workflow_run"]["workflows"] == [
            "SemVer Release",
            "Publish Dev Channel",
        ]
        # A dispatched dev build from another branch must never be mirrored.
        assert triggers["workflow_run"]["branches"] == ["master"]
        gate = _workflow(_MIRROR)["jobs"]["gate"]["steps"][0]
        assert "head_branch" in gate["env"]["TRIGGER_BRANCH"]
        assert '"$TRIGGER_BRANCH" != master' in gate["run"]

    def test_gate_keys_on_the_jobs_that_publish_the_pin(self) -> None:
        gate = _workflow(_MIRROR)["jobs"]["gate"]["steps"][0]["run"]
        jobs = {
            job["name"]
            for path in (
                _WORKFLOWS / "publish-dev.yml",
                _WORKFLOWS / "semver-release.yml",
            )
            for job in _workflow(path)["jobs"].values()
            if "name" in job
        }
        assert "Semantic Release" in jobs
        assert "Create GitHub pre-release" in jobs
        assert 'job="Semantic Release"' in gate
        assert 'job="Create GitHub pre-release"' in gate

    def test_dev_leg_pins_the_version_the_dev_build_uploaded(self) -> None:
        # Recomputing the number in the mirror could name a build PyPI never
        # got, or one built from a different commit.
        publish = _workflow(_WORKFLOWS / "publish-dev.yml")["jobs"]["prepare"]
        uploads = [
            step["with"]["name"]
            for step in publish["steps"]
            if "upload-artifact" in step.get("uses", "")
        ]
        mirror = _workflow(_MIRROR)["jobs"]["sync"]["steps"]
        downloads = [
            step["with"]["name"]
            for step in mirror
            if "download-artifact" in step.get("uses", "")
        ]
        assert uploads == downloads == ["dev-version"]
        resolve = next(
            s
            for s in mirror
            if s.get("name") == "Resolve the release this run publishes"
        )
        assert "dev_version.sh" not in resolve["run"]

    def test_tags_the_snapshot_after_it_has_been_pushed(self) -> None:
        names = _sync_step_names()
        assert (
            names.index("Stage snapshot")
            < names.index("Commit and push")
            < names.index("Tag the mirror")
        )

    def test_stable_leg_keeps_the_workflows_own_scripts(self) -> None:
        # A recovery dispatch runs this workflow from master against an older
        # tag; checking the tag out over the working tree would run that
        # tag's scripts with arguments only master's understand.
        steps = _workflow(_MIRROR)["jobs"]["sync"]["steps"]
        resolve = next(
            s
            for s in steps
            if s.get("name") == "Resolve the release this run publishes"
        )
        stage = next(s for s in steps if s.get("name") == "Stage snapshot")
        assert "git checkout" not in resolve["run"]
        assert '"$SRC/custom_components/ha_mcp_tools"' in stage["run"]
        # hacs.json's Home Assistant minimum ships with the snapshot's component.
        assert 'cp "$SRC/hacs.json" "$SRC/LICENSE" /tmp/mirror/' in stage["run"]

    @pytest.mark.parametrize(
        ("trigger", "expected"), [("release-of-c0", "1.0.0"), ("", "1.1.0")]
    )
    def test_stable_leg_syncs_the_release_its_trigger_cut(
        self, tmp_path: Path, trigger: str, expected: str
    ) -> None:
        # Runs queue: a run for release 1.0.0 that waits while 1.1.0 lands must
        # still tag 1.0.0. A recovery dispatch (no trigger) re-tags the newest.
        repo = tmp_path / "repo"
        repo.mkdir()

        def git(*args: str) -> str:
            return subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "-c",
                    "user.name=t",
                    "-c",
                    "user.email=t@t",
                    *args,
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        git("init", "-q", "-b", "master")
        shas = []
        for n, tag in enumerate(["", "v1.0.0", "", "v1.1.0"]):
            git("commit", "-q", "--allow-empty", "-m", str(n))
            shas.append(git("rev-parse", "HEAD"))
            if tag:
                git("tag", tag)
        resolve = next(
            s
            for s in _workflow(_MIRROR)["jobs"]["sync"]["steps"]
            if s.get("name") == "Resolve the release this run publishes"
        )
        output = tmp_path / "out"
        result = subprocess.run(
            ["bash", "-e", "-c", resolve["run"]],
            cwd=repo,
            env={
                "PATH": "/usr/bin:/bin",
                "CHANNEL": "stable",
                "TRIGGER_SHA": shas[0] if trigger else "",
                "RUNNER_TEMP": str(tmp_path),
                "GITHUB_OUTPUT": str(output),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert f"version={expected}" in output.read_text().splitlines()

    def test_snapshot_is_stamped(self) -> None:
        stage = next(
            step
            for step in _workflow(_MIRROR)["jobs"]["sync"]["steps"]
            if step.get("name") == "Stage snapshot"
        )
        assert "scripts/stamp_component_version.py" in stage["run"]

    def test_a_dev_build_tags_its_stamp_and_leaves_main_on_masters_component(
        self, tmp_path: Path
    ) -> None:
        # The mirror's main matches master; only the dev tag's commit carries
        # the dev stamp, as publish-dev.yml does here.
        def git(*args: str, cwd: Path = tmp_path) -> str:
            return subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                cwd=cwd,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        remote = tmp_path / "remote.git"
        clone = tmp_path / "mirror"
        src = tmp_path / "src"
        git("init", "-q", "--bare", "-b", "main", str(remote))
        git("clone", "-q", f"file://{remote}", str(clone))
        git("commit", "-q", "--allow-empty", "-m", "previous", cwd=clone)
        git("push", "-q", "origin", "main", cwd=clone)
        # As git holds it: the wheels, the page scripts and the two archives are
        # built, not committed.
        shutil.copytree(
            _COMPONENT,
            src / "custom_components" / "ha_mcp_tools",
            ignore=shutil.ignore_patterns(
                "*.whl",
                "private-imports.zip",
                "core-js.js",
                "linkedom.js",
                "__pycache__",
            ),
        )
        for name in ("hacs.json", "LICENSE"):
            shutil.copy(_REPO_ROOT / name, src / name)
        # The tag step's release notes need the main repository's history.
        stub = tmp_path / "stub"
        stub.mkdir()
        (stub / "python3").write_text(
            '#!/bin/sh\nfor last; do :; done\necho notes > "$last"\n'
        )
        (stub / "python3").chmod(0o755)
        dev_build = tmp_path / "dev-version"
        dev_build.mkdir()
        env = {
            "RUNNER_TEMP": str(tmp_path),
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "CHANNEL": "dev",
            "GITHUB_REPOSITORY": "o/r",
            "SOURCE_SHA": "abc",
            "SRC": str(src),
            "VER": "99.0.0",
            "PIN": "99.0.0.dev7",
            "DIST": "ha-mcp-dev",
            "TAG": "v99.0.0-dev.7",
        }
        steps = {s.get("name"): s for s in _workflow(_MIRROR)["jobs"]["sync"]["steps"]}

        for name in (
            "Stage snapshot",
            "Commit and push",
            "Stamp the dev snapshot",
            "Tag the mirror",
        ):
            script = (
                steps[name]["run"]
                .replace("/tmp/mirror", str(clone))
                .replace("${{ steps.release.outputs.pin }}", env["PIN"])
                .replace("${{ steps.release.outputs.dist }}", env["DIST"])
            )
            step_env = env
            if name == "Tag the mirror":
                step_env = {**env, "PATH": f"{stub}:/usr/bin:/bin"}
            result = subprocess.run(
                ["bash", "-e", "-c", script],
                cwd=_REPO_ROOT,
                env=step_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, f"{name}: {result.stderr}"

        manifest = "custom_components/ha_mcp_tools/manifest.json"
        on_main = json.loads(git("show", f"main:{manifest}", cwd=remote))
        tagged = json.loads(git("show", f"v99.0.0-dev.7:{manifest}", cwd=remote))
        assert on_main == json.loads((_COMPONENT / "manifest.json").read_text())
        assert tagged["version"] == env["PIN"]
        assert tagged["requirements"] == []
        # The release's ZIP carries the bundle; the branch and the tag only pin it.
        bundle = "custom_components/ha_mcp_tools/bundle"
        for ref in ("main", "v99.0.0-dev.7"):
            assert git(
                "ls-tree", "-r", "--name-only", ref, "--", bundle, cwd=remote
            ) == (
                f"{bundle}/core-js.json\n{bundle}/linkedom.json\n{bundle}/wheels.json"
            )
        stamped = git(
            "show", "v99.0.0-dev.7:custom_components/ha_mcp_tools/const.py", cwd=remote
        )
        assert 'COMPONENT_VERSION = "99.0.0.dev7"' in stamped
        assert "BUNDLED_SERVER_VERSION = COMPONENT_VERSION" in stamped


def _release_on_tag_step(name: str) -> dict[Any, Any]:
    return next(
        s
        for s in _workflow(_RELEASE_ON_TAG)["jobs"]["release"]["steps"]
        if s.get("name") == name
    )


# Newest first, as the releases API lists them.
_DEV_TAGS = ["v9.0.1-dev.1"]
_DEV_TAGS += [f"v9.0.0-dev.{n}" for n in (1001, 1000, 999, 998, 997, 996)]
_DEV_TAGS += ["v2.2.3-dev.423"]
_OLD_DEV_TAGS = ["v2.2.3-dev.423", "v9.0.0-dev.996", "v9.0.0-dev.997"]


class TestMirrorReleaseOnTag:
    def test_keeps_as_many_dev_pre_releases_as_the_main_repository(self) -> None:
        # Past the Marketplace's 30-release window a stable release behind the dev
        # builds is no longer seen, so the mirror prunes like publish-dev.yml.
        prune = _release_on_tag_step("Keep the newest five dev pre-releases")
        retire = _release_on_tag_step("Retire superseded dev pre-releases")
        main_cleanup = (_WORKFLOWS / "publish-dev.yml").read_text(encoding="utf-8")
        keep = re.compile(r"tail -n \+(\d+)")
        assert keep.findall(prune["run"]) == keep.findall(main_cleanup)
        # Dev tags prune; stable tags retire.
        assert prune["if"] == retire["if"].replace("!", "")
        names = [
            s.get("name")
            for s in _workflow(_RELEASE_ON_TAG)["jobs"]["release"]["steps"]
        ]
        assert names.index("Create release for tag") < names.index(prune["name"])

    @pytest.mark.parametrize(
        ("tags", "fail", "attempted", "succeeds"),
        [
            pytest.param(_DEV_TAGS, {}, _OLD_DEV_TAGS, True, id="older-builds-pruned"),
            pytest.param(
                _DEV_TAGS[1:],
                {"GITHUB_REF_NAME": _DEV_TAGS[0]},
                _OLD_DEV_TAGS,
                True,
                id="listing-misses-the-new-release",
            ),
            pytest.param(
                [],
                {"GITHUB_REF_NAME": _DEV_TAGS[0]},
                [],
                True,
                id="first-dev-release",
            ),
            pytest.param(
                _DEV_TAGS,
                {"FAIL_DELETE": "v9.0.0-dev.996"},
                _OLD_DEV_TAGS,
                False,
                id="failed-delete-still-tries-the-rest",
            ),
            pytest.param(_DEV_TAGS, {"FAIL_API": "1"}, [], False, id="failed-listing"),
        ],
    )
    def test_prunes_the_older_dev_pre_releases(
        self,
        tmp_path: Path,
        tags: list[str],
        fail: dict[str, str],
        attempted: list[str],
        succeeds: bool,
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        listing = tmp_path / "listing"
        listing.write_text("".join(f"{t}\n" for t in tags))
        deleted = tmp_path / "deleted"
        deleted.touch()
        fake_gh = bin_dir / "gh"
        fake_gh.write_text(
            "#!/bin/sh\n"
            'case "$1 $2" in\n'
            f'  "api --paginate") [ -n "$FAIL_API" ] && exit 1; cat {listing} ;;\n'
            f'  "release delete") echo "$3" >> {deleted}\n'
            '    [ "$3" = "$FAIL_DELETE" ] && exit 1 ;;\n'
            "esac\n"
            "exit 0\n"
        )
        fake_gh.chmod(0o755)

        result = subprocess.run(
            [
                "bash",
                "-e",
                "-c",
                _release_on_tag_step("Keep the newest five dev pre-releases")["run"],
            ],
            env={
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "GITHUB_REPOSITORY": "o/r",
                **fail,
            },
            capture_output=True,
            text=True,
            check=False,
        )

        assert (result.returncode == 0) is succeeds, result.stderr
        assert sorted(deleted.read_text().split()) == attempted


class TestDevVersionScript:
    def test_uses_the_semantic_release_version_the_release_runs(self) -> None:
        # The dev builds' base must be what the real release would cut, so the
        # script's pinned CLI must match the release workflow's action pin.
        script = _DEV_VERSION.read_text(encoding="utf-8")
        release = (_WORKFLOWS / "semver-release.yml").read_text(encoding="utf-8")
        script_version = re.search(r'PSR_VERSION="([\d.]+)"', script)
        action_version = re.search(
            r"python-semantic-release/python-semantic-release@\S+ # v([\d.]+)", release
        )
        assert script_version and action_version
        assert script_version.group(1) == action_version.group(1)

    def test_server_pin_names_match_the_component(self) -> None:
        # server_pin.py loads without Home Assistant, so it cannot import
        # const.py and repeats the distribution names.
        def load(name: str) -> Any:
            spec = importlib.util.spec_from_file_location(
                f"_parity_{name}", _COMPONENT / f"{name}.py"
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

        const = load("const")
        assert load("server_pin").SERVER_DISTS == (
            const.DIST_NAME_STABLE,
            const.DIST_NAME_DEV,
        )

    def test_the_dev_app_builds_on_every_push_the_dev_channel_publishes(self) -> None:
        """The server requires the component's own version, so the dev app's
        server and the component's pre-release must come from the same pushes."""

        def push_filter(workflow: str) -> object:
            data = yaml.safe_load((_WORKFLOWS / workflow).read_text(encoding="utf-8"))
            return (data.get("on") or data[True])["push"]

        assert push_filter("addon-publish-dev.yml") == push_filter("publish-dev.yml")

    @pytest.mark.parametrize("workflow", ["publish-dev.yml", "addon-publish-dev.yml"])
    def test_every_dev_surface_uses_the_script(self, workflow: str) -> None:
        assert "DEV_VERSION=$(scripts/dev_version.sh)" in (
            _WORKFLOWS / workflow
        ).read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        ("event", "expected"),
        [("push", "9.0.0.dev2"), ("workflow_dispatch", "9.0.0.dev3")],
    )
    def test_counts_the_built_commit_on_push(
        self, tmp_path: Path, event: str, expected: str
    ) -> None:
        # A push build whose checkout finds master already advanced must not
        # take the next push's number: PyPI keeps the first upload, so the
        # newer build would be dropped while the component pre-release pinned it.
        repo = tmp_path / "repo"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_uvx = bin_dir / "uvx"
        fake_uvx.write_text("#!/bin/sh\necho 9.0.0\n")
        fake_uvx.chmod(0o755)

        def git(*args: str) -> None:
            subprocess.run(
                ["git", "-C", str(repo), *args], check=True, capture_output=True
            )

        repo.mkdir()
        git("init", "-q", "-b", "master")
        for n in range(3):
            git(
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                str(n),
            )
        git("update-ref", "refs/remotes/origin/master", "HEAD")
        git("reset", "-q", "--hard", "HEAD~1")

        result = subprocess.run(
            ["bash", str(_DEV_VERSION)],
            cwd=repo,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "GITHUB_EVENT_NAME": event},
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected

    def test_a_dispatch_from_another_branch_uses_masters_next_release(
        self, tmp_path: Path
    ) -> None:
        # semantic-release only versions the master release group: on any
        # other branch it prints nothing, so the script computes the next
        # release from origin/master and must leave no worktree behind.
        repo = tmp_path / "repo"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_uvx = bin_dir / "uvx"
        fake_uvx.write_text(
            "#!/bin/sh\n"
            'case "$(git symbolic-ref --short HEAD)" in master*) echo 9.0.0;; esac\n'
        )
        fake_uvx.chmod(0o755)

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                check=True,
                capture_output=True,
                text=True,
            ).stdout

        repo.mkdir()
        git("init", "-q", "-b", "master")
        for n in range(3):
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                "--allow-empty", "-m", str(n))  # fmt: skip
        git("update-ref", "refs/remotes/origin/master", "HEAD")
        git("checkout", "-q", "-b", "feature")

        result = subprocess.run(
            ["bash", str(_DEV_VERSION)],
            cwd=repo,
            env={
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "GITHUB_EVENT_NAME": "workflow_dispatch",
            },
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "9.0.0.dev3"
        assert git("branch", "--list", "master-dev-version-*") == ""
        assert len(git("worktree", "list").splitlines()) == 1


class TestReleaseStamping:
    def test_semantic_release_stamps_the_component(self) -> None:
        pyproject = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        for variable in (
            "custom_components/ha_mcp_tools/manifest.json:version",
            "custom_components/ha_mcp_tools/const.py:COMPONENT_VERSION",
        ):
            assert f'"{variable}"' in pyproject


@pytest.fixture
def component(tmp_path: Path) -> Path:
    target = tmp_path / "ha_mcp_tools"
    target.mkdir()
    for name in ("manifest.json", "const.py"):
        shutil.copy(_COMPONENT / name, target / name)
    return target


def _stamp(
    component: Path, version: str, pin: str, dist: str = "ha-mcp"
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(_STAMP),
            "--component-dir",
            str(component),
            "--version",
            version,
            "--pin",
            pin,
            "--dist",
            dist,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


class TestStampComponentVersion:
    def test_stamps_a_dev_pre_release(self, component: Path) -> None:
        result = _stamp(component, "9.0.0", "9.0.0.dev2901", dist="ha-mcp-dev")

        assert result.returncode == 0, result.stderr
        manifest = json.loads((component / "manifest.json").read_text())
        assert manifest["version"] == "9.0.0"
        assert manifest["requirements"] == []
        assert (
            'BUNDLED_SERVER_VERSION = "9.0.0.dev2901"'
            in (component / "const.py").read_text()
        )
        assert 'COMPONENT_VERSION = "9.0.0"' in (component / "const.py").read_text()

    def test_restamps_a_dev_snapshot(self, component: Path) -> None:
        _stamp(component, "9.0.0", "9.0.0.dev1", dist="ha-mcp-dev")

        result = _stamp(component, "9.0.0", "9.0.0.dev2", dist="ha-mcp-dev")

        assert result.returncode == 0, result.stderr
        manifest = json.loads((component / "manifest.json").read_text())
        assert manifest["requirements"] == []
        assert (
            'BUNDLED_SERVER_VERSION = "9.0.0.dev2"'
            in (component / "const.py").read_text()
        )

    def test_stable_stamp_replaces_a_dev_build(self, component: Path) -> None:
        dev = _stamp(component, "9.0.0", "9.0.0.dev1", dist="ha-mcp-dev")
        assert dev.returncode == 0, dev.stderr

        stable = _stamp(component, "9.0.0", "9.0.0")

        assert stable.returncode == 0, stable.stderr
        constants = runpy.run_path(str(component / "const.py"))
        assert constants["COMPONENT_VERSION"] == "9.0.0"
        assert constants["BUNDLED_SERVER_VERSION"] == "9.0.0"

    def test_a_release_from_before_the_bundle_gets_its_server_pin(
        self, component: Path
    ) -> None:
        """The mirror can still re-tag a release whose manifest pins the server."""
        const = component / "const.py"
        const.write_text(
            "".join(
                line
                for line in const.read_text().splitlines(keepends=True)
                if not line.startswith("BUNDLED_SERVER_VERSION = ")
            )
        )
        manifest_path = component / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["requirements"] = ["ruamel.yaml>=0.18.0", "ha-mcp==8.0.0"]
        manifest_path.write_text(json.dumps(manifest))

        result = _stamp(component, "9.0.0", "9.0.0.dev1", dist="ha-mcp-dev")

        assert result.returncode == 0, result.stderr
        assert json.loads(manifest_path.read_text())["requirements"] == [
            "ruamel.yaml>=0.18.0",
            "ha-mcp-dev==9.0.0.dev1",
        ]

    def test_the_component_identifies_the_exact_dev_build(
        self, component: Path
    ) -> None:
        version = "9.0.0.dev2901"
        result = _stamp(component, version, version, dist="ha-mcp-dev")

        assert result.returncode == 0, result.stderr
        assert (
            json.loads((component / "manifest.json").read_text())["version"] == version
        )

    def test_refuses_a_malformed_dev_suffix(self, component: Path) -> None:
        result = _stamp(component, "9.0.0.dev", "9.0.0.dev1")

        assert result.returncode == 1
        assert "X.Y.Z" in result.stderr

    def test_refuses_a_manifest_that_would_install_an_extra_dependency(
        self, component: Path
    ) -> None:
        manifest = json.loads((component / "manifest.json").read_text())
        manifest["requirements"] = ["example==1"]
        (component / "manifest.json").write_text(json.dumps(manifest))

        result = _stamp(component, "9.0.0", "9.0.0.dev1")

        assert result.returncode == 1
        assert "empty requirements list" in result.stderr
