"""Unit tests for scripts/check_ha_constraint_alignment.py (#2135/#2146).

The script is the mechanical link between ha-mcp's direct dependencies and
HA core's ``package_constraints.txt``: where HA pins exactly we must admit
the pin with a floor only, and where HA is loose we must not pin exactly (the
forced in-place replacement that tears packages). These tests pin the two rules offline; the
Fast Checks CI lane runs the script against the live constraints of the HA
version the e2e lanes test.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from packaging.requirements import Requirement

_REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import check_ha_constraint_alignment as checker  # noqa: E402

_CONSTRAINTS_SAMPLE = """
# comment line
--extra-index-url https://example.invalid
websockets>=15.0.1
httpx==0.28.1
PyJWT==2.12.1
grpcio==1.72.1;python_version>='3.11'
not a requirement line
"""


class TestParseRequirementLines:
    def test_parses_names_canonically_and_skips_noise(self):
        constraints = checker.parse_requirement_lines(_CONSTRAINTS_SAMPLE)
        assert set(constraints) == {"websockets", "httpx", "pyjwt", "grpcio"}
        assert str(constraints["websockets"]) == ">=15.0.1"
        assert str(constraints["httpx"]) == "==0.28.1"


class TestCheckAlignment:
    def test_exact_ha_pin_admitted_by_floor_passes(self):
        violations = checker.check_alignment(
            [Requirement("cryptography>=48.0.0")],
            checker.parse_requirement_lines("cryptography==48.0.1"),
        )
        assert violations == []

    @pytest.mark.parametrize(
        ("ours", "capped"),
        [
            # The #3418 shape: Core moved to cryptography 51 and the ceiling
            # stopped ha-mcp from following it.
            ("cryptography>=48.0.0,<51", "<51"),
            ("cryptography==48.0.1", "==48.0.1"),
            ("cryptography~=48.0", "~=48.0"),
            ("cryptography>=48.0.0,!=51.*", "!=51.*"),
        ],
    )
    def test_ceiling_or_pin_on_a_package_ha_pins_blocks_the_next_core_update(
        self, ours: str, capped: str
    ):
        """A Core update that moves its pin past ours cannot be locked."""
        violations = checker.check_alignment(
            [Requirement(ours)],
            checker.parse_requirement_lines("cryptography==48.0.1"),
        )
        assert len(violations) == 1
        assert capped in violations[0]
        assert "Keep the floor" in violations[0]

    def test_ceiling_a_vendored_wheel_declares_is_kept(self, tmp_path: Path):
        """A vendored wheel's own limit must stay declared, whatever HA pins."""
        (tmp_path / "fastmcp").mkdir()
        (tmp_path / "fastmcp" / "REQUIRES.txt").write_text(
            "pyyaml<7.0,>=6.0\n", encoding="utf-8"
        )
        violations = checker.check_alignment(
            [Requirement("pyyaml>=6.0,<7.0"), Requirement("httpx>=0.28.1,<0.29")],
            checker.parse_requirement_lines("PyYAML==6.0.3\nhttpx==0.28.1"),
            checker.vendored_clauses(tmp_path),
        )
        assert len(violations) == 1
        assert violations[0].startswith("httpx:")

    def test_exact_ha_pin_excluded_by_our_pin_fails(self):
        violations = checker.check_alignment(
            [Requirement("pydantic==2.13.5")],
            checker.parse_requirement_lines("pydantic==2.13.4"),
        )
        assert len(violations) == 1
        assert "pydantic" in violations[0]
        assert "realign" in violations[0]

    def test_loose_ha_constraint_with_our_exact_pin_fails(self):
        # The literal #2146 shape: HA floors websockets, ha-mcp pinned it.
        violations = checker.check_alignment(
            [Requirement("websockets==17.0")],
            checker.parse_requirement_lines("websockets>=15.0.1"),
        )
        assert len(violations) == 1
        assert "websockets" in violations[0]
        assert "torn-install" in violations[0]

    def test_loose_ha_constraint_with_our_range_passes(self):
        violations = checker.check_alignment(
            [Requirement("websockets>=15.0.1,<18")],
            checker.parse_requirement_lines("websockets>=15.0.1"),
        )
        assert violations == []

    def test_dependency_ha_does_not_constrain_is_ignored(self):
        violations = checker.check_alignment(
            [Requirement("fastmcp==3.4.5")],
            checker.parse_requirement_lines("websockets>=15.0.1"),
        )
        assert violations == []


class TestRepoPyprojectIsAligned:
    """The repo's own dependency list passes both rules offline.

    Uses a constraints sample frozen from the HA release the suite pins
    (HA_TEST_IMAGE / HA_IMAGE_GHCR), covering the packages ha-mcp actually
    shares with HA — the live check against that same version runs in CI
    (the Fast Checks lane), where drift on either side should fail the PR
    that introduces it, not this offline test.
    """

    def test_current_pyproject_has_no_violations(self):
        dependencies = checker.direct_dependencies(
            (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )
        # Verbatim from homeassistant/package_constraints.txt @ 2026.9.0.
        frozen_2026_9_0 = "\n".join(
            [
                "websockets>=15.0.1",
                "httpx==0.28.1",
                "pydantic==2.13.4",
                "cryptography==48.0.1",
                "packaging>=23.1",
                "typing-extensions>=4.16.0,<5.0",
            ]
        )
        violations = checker.check_alignment(
            dependencies, checker.parse_requirement_lines(frozen_2026_9_0)
        )
        assert violations == []


_LOCK_SAMPLE = """
version = 1

[[package]]
name = "ha-mcp"
version = "1.0"
source = { editable = "." }
dependencies = [
    { name = "pydantic", extra = ["email"] },
    { name = "httpx" },
]

[package.dev-dependencies]
dev = [{ name = "openai" }]

[[package]]
name = "pydantic"
version = "2.13.5"
dependencies = [{ name = "pydantic-core" }]

[package.optional-dependencies]
email = [{ name = "email-validator" }]

[[package]]
name = "pydantic-core"
version = "2.46.5"

[[package]]
name = "email-validator"
version = "2.3.0"

[[package]]
name = "httpx"
version = "0.28.1"
dependencies = [{ name = "httpx" }]

[[package]]
name = "openai"
version = "3.37.0"
"""


class TestLockAlignment:
    def test_closure_follows_extras_and_leaves_out_dev_tools(self):
        locked = checker.locked_runtime_versions(_LOCK_SAMPLE)
        assert locked == {
            "pydantic": "2.13.5",
            "pydantic-core": "2.46.5",
            "email-validator": "2.3.0",
            "httpx": "0.28.1",
        }

    def test_runtime_package_off_ha_pin_names_the_sync_command(self):
        violations = checker.check_lock_alignment(
            checker.locked_runtime_versions(_LOCK_SAMPLE),
            checker.parse_requirement_lines("pydantic==2.14.1\nhttpx==0.28.1\n"),
        )
        assert len(violations) == 1
        assert "pydantic==2.14.1" in violations[0]
        assert "--sync-lock" in violations[0]

    def test_dev_tool_off_ha_pin_is_not_a_violation(self):
        violations = checker.check_lock_alignment(
            checker.locked_runtime_versions(_LOCK_SAMPLE),
            checker.parse_requirement_lines("openai==3.26.0\n"),
        )
        assert violations == []

    def test_loose_ha_constraint_does_not_bind_the_lock(self):
        violations = checker.check_lock_alignment(
            checker.locked_runtime_versions(_LOCK_SAMPLE),
            checker.parse_requirement_lines("pydantic>=2\n"),
        )
        assert violations == []

    def test_main_fails_on_lock_drift_only_when_lock_is_given(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text(_LOCK_SAMPLE, encoding="utf-8")
        constraints = tmp_path / "cons.txt"
        constraints.write_text("pydantic-core==2.50.1\n", encoding="utf-8")
        assert checker.main(["--constraints-file", str(constraints)]) == 0
        assert (
            checker.main(["--constraints-file", str(constraints), "--lock", str(lock)])
            == 1
        )

    def test_lock_missing_a_referenced_package_exits_two(self, tmp_path):
        """An unreadable lock is not a constraint violation (exit 1)."""
        lock = tmp_path / "uv.lock"
        lock.write_text(
            '[[package]]\nname = "ha-mcp"\nversion = "1.0"\n'
            'dependencies = [{ name = "missing" }]\n',
            encoding="utf-8",
        )
        constraints = tmp_path / "cons.txt"
        constraints.write_text("pydantic==2.14.1\n", encoding="utf-8")
        assert (
            checker.main(["--constraints-file", str(constraints), "--lock", str(lock)])
            == 2
        )


class TestSyncLock:
    def test_relocks_each_runtime_package_onto_ha_pin(self, tmp_path, monkeypatch):
        lock = tmp_path / "uv.lock"
        lock.write_text(_LOCK_SAMPLE, encoding="utf-8")
        commands: list[list[str]] = []

        def fake_run(command, **kwargs):
            commands.append(command)
            lock.write_text(
                _LOCK_SAMPLE.replace('version = "2.13.5"', 'version = "2.14.1"'),
                encoding="utf-8",
            )

        monkeypatch.setattr(checker.subprocess, "run", fake_run)
        constraints = checker.parse_requirement_lines(
            "pydantic==2.14.1\nopenai==3.26.0\nhttpx==0.28.1\n"
        )
        assert checker.sync_lock(lock, constraints) == 0
        assert commands == [["uv", "lock", "--upgrade-package", "pydantic==2.14.1"]]

    def test_reports_a_pin_the_relock_could_not_reach(self, tmp_path, monkeypatch):
        lock = tmp_path / "uv.lock"
        lock.write_text(_LOCK_SAMPLE, encoding="utf-8")
        monkeypatch.setattr(checker.subprocess, "run", lambda *a, **k: None)
        constraints = checker.parse_requirement_lines("pydantic==2.14.1\n")
        assert checker.sync_lock(lock, constraints) == 1

    def test_aligned_lock_is_left_alone(self, tmp_path, monkeypatch):
        lock = tmp_path / "uv.lock"
        lock.write_text(_LOCK_SAMPLE, encoding="utf-8")

        def fail_run(*args, **kwargs):
            raise AssertionError("uv lock ran on an aligned lock")

        monkeypatch.setattr(checker.subprocess, "run", fail_run)
        constraints = checker.parse_requirement_lines("pydantic==2.13.5\n")
        assert checker.sync_lock(lock, constraints) == 0

    def test_failed_relock_exits_two(self, tmp_path, monkeypatch):
        lock = tmp_path / "uv.lock"
        lock.write_text(_LOCK_SAMPLE, encoding="utf-8")

        def failing_run(command, **kwargs):
            raise checker.subprocess.CalledProcessError(1, command)

        monkeypatch.setattr(checker.subprocess, "run", failing_run)
        constraints = checker.parse_requirement_lines("pydantic==2.14.1\n")
        assert checker.sync_lock(lock, constraints) == 2

    def test_dev_group_core_pins_follow_the_e2e_image(self):
        """Renovate moves all three together; uv.lock is checked against this Core."""
        image = re.search(
            r'^_DEFAULT_HA_TEST_IMAGE = "ghcr\.io/home-assistant/home-assistant:(.+)"$',
            (_REPO_ROOT / "tests" / "test_constants.py").read_text(encoding="utf-8"),
            re.M,
        )
        assert image is not None
        pyproject = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        assert checker.dev_group_core_version(pyproject) == image.group(1)
        assert f'"pytest-homeassistant=={image.group(1)}"' in pyproject


class TestMarkerAndOperatorHandling:
    def test_false_marker_clause_is_excluded(self):
        constraints = checker.parse_requirement_lines(
            "fakelib==1.0;python_version<'3.0'\nreallib==2.0\n"
        )
        assert "fakelib" not in constraints
        assert str(constraints["reallib"]) == "==2.0"

    def test_true_marker_clause_is_kept(self):
        # python_version >= 3.11 is true on every interpreter this repo runs.
        constraints = checker.parse_requirement_lines(
            "grpcio==1.72.1;python_version>='3.11'"
        )
        assert str(constraints["grpcio"]) == "==1.72.1"

    def test_duplicate_applicable_entries_combine(self):
        constraints = checker.parse_requirement_lines("multidict>=6.0\nmultidict<7.0\n")
        combined = constraints["multidict"]
        assert combined.contains("6.5")
        assert not combined.contains("7.1")

    def test_arbitrary_equality_pin_counts_as_exact(self):
        # PEP 440 ``===`` must not evade rule 2's exact-pin detection.
        violations = checker.check_alignment(
            [Requirement("websockets===17.0")],
            checker.parse_requirement_lines("websockets>=15.0.1"),
        )
        assert len(violations) == 1


class TestMainExitCodes:
    """The Fast Checks CI lane invokes main(); its exit codes are the contract."""

    def test_clean_alignment_exits_zero(self, tmp_path):
        constraints = tmp_path / "cons.txt"
        constraints.write_text("websockets>=15.0.1\nhttpx==0.28.1\n", encoding="utf-8")
        assert checker.main(["--constraints-file", str(constraints)]) == 0

    def test_violation_exits_one(self, tmp_path):
        # HA pinning python-dotenv to a version our exact pin excludes -> rule 1.
        constraints = tmp_path / "cons.txt"
        constraints.write_text("python-dotenv==0.0.1\n", encoding="utf-8")
        assert checker.main(["--constraints-file", str(constraints)]) == 1

    def test_unparseable_constraints_exit_two(self, tmp_path):
        constraints = tmp_path / "cons.txt"
        constraints.write_text("# nothing but comments\n", encoding="utf-8")
        assert checker.main(["--constraints-file", str(constraints)]) == 2


class TestFetchFailurePath:
    """The fetch budget the CI job's timeout is sized against.

    pr.yml runs this check as a step of the Fast Checks lane and treats
    EXIT_CONSTRAINTS_UNREACHABLE as a fail-open warning on the reasoning
    that a fetch failure resolves FAST and distinctly. That lane's 15-minute
    budget is shared with every other fast check, so restoring a long timeout
    or a trailing sleep would push the worst case past it, turning that clean
    exit into an opaque runner kill — the exact outcome the comments say must
    not happen.
    """

    def _patch_fetch(self, monkeypatch, *, sleeps, attempts):
        def boom(*_args, **_kwargs):
            attempts.append(len(sleeps))  # waits taken before this attempt
            raise checker.urllib.error.URLError("network down")

        monkeypatch.setattr(checker.urllib.request, "urlopen", boom)
        monkeypatch.setattr(checker.time, "sleep", sleeps.append)

    def test_unreachable_constraints_exit_is_the_fail_open_sentinel(self, monkeypatch):
        """Only THIS code may fail open, and it must not be 2.

        pr.yml warns-and-passes on the sentinel alone. Were it 2, argparse's
        usage-error exit and uv's own exit 2 would land in the same branch,
        leaving the gate permanently green while checking nothing.
        """
        sleeps: list[float] = []
        attempts: list[int] = []
        self._patch_fetch(monkeypatch, sleeps=sleeps, attempts=attempts)
        assert (
            checker.main(["--ha-version", "2026.8.0"])
            == checker.EXIT_CONSTRAINTS_UNREACHABLE
        )
        assert checker.EXIT_CONSTRAINTS_UNREACHABLE != 2

    def test_permanent_http_error_fails_hard_instead_of_failing_open(self, monkeypatch):
        """A moved constraints file must red-light the PR, not warn.

        A 404 is not an outage — it means HA renamed or moved
        package_constraints.txt, or the version ref does not exist. Retrying
        cannot fix it, and returning the network sentinel would let CI
        swallow it silently on every future PR.
        """
        attempts: list[int] = []

        def gone(*_args, **_kwargs):
            attempts.append(1)
            raise checker.urllib.error.HTTPError(
                "https://example.invalid/c.txt", 404, "Not Found", {}, None
            )

        monkeypatch.setattr(checker.urllib.request, "urlopen", gone)
        monkeypatch.setattr(checker.time, "sleep", lambda _s: None)

        with pytest.raises(SystemExit) as exc:
            checker.main(["--ha-version", "2026.8.0"])

        assert exc.value.code == 1
        assert len(attempts) == 1, "a permanent 4xx must not be retried"

    @pytest.mark.parametrize("code", [408, 429])
    def test_throttling_is_transient_not_permanent(self, monkeypatch, code):
        """429/408 must retry and then fail OPEN, not red-light the PR.

        raw.githubusercontent throttles shared CI runners; treating that as
        a permanent 4xx would fail every open PR for someone else's rate
        limit — the exact outcome the sentinel exists to prevent.
        """
        attempts: list[int] = []
        sleeps: list[float] = []

        def throttled(*_args, **_kwargs):
            attempts.append(1)
            raise checker.urllib.error.HTTPError(
                "https://example.invalid/c.txt", code, "Too Many Requests", {}, None
            )

        monkeypatch.setattr(checker.urllib.request, "urlopen", throttled)
        monkeypatch.setattr(checker.time, "sleep", sleeps.append)

        assert (
            checker.main(["--ha-version", "2026.8.0"])
            == checker.EXIT_CONSTRAINTS_UNREACHABLE
        )
        assert len(attempts) > 1
        assert len(sleeps) == len(attempts) - 1

    def test_retries_have_no_trailing_sleep(self, monkeypatch):
        sleeps: list[float] = []
        attempts: list[int] = []
        self._patch_fetch(monkeypatch, sleeps=sleeps, attempts=attempts)
        checker.main(["--ha-version", "2026.8.0"])
        assert len(attempts) > 1
        assert attempts == list(range(len(attempts))), (
            "each retry follows one more wait"
        )
        assert len(sleeps) == len(attempts) - 1, (
            "a sleep after the final attempt is pure waste and pushes the "
            "worst case toward the job timeout"
        )
        assert all(delay > 0 for delay in sleeps), "a retry must wait"

    def test_worst_case_fits_well_inside_the_job_timeout(self, monkeypatch):
        timeouts: list[float] = []
        sleeps: list[float] = []

        def unreachable(_url, *, timeout):
            timeouts.append(timeout)
            raise checker.urllib.error.URLError("network down")

        monkeypatch.setattr(checker.urllib.request, "urlopen", unreachable)
        monkeypatch.setattr(checker.time, "sleep", sleeps.append)
        assert (
            checker.main(["--ha-version", "2026.8.0"])
            == checker.EXIT_CONSTRAINTS_UNREACHABLE
        )
        assert timeouts
        budget = sum(timeouts) + sum(sleeps)
        assert budget <= 60, (
            f"worst-case fetch is {budget}s; the shared Fast Checks job must "
            "reach the fail-open exit before its timeout"
        )

    def test_unreadable_local_file_exits_two(self, tmp_path):
        missing = tmp_path / "nope.txt"
        assert checker.main(["--constraints-file", str(missing)]) == 2


class TestMarkerSkipIsAnnounced:
    def test_skipped_marker_clause_is_reported_on_stderr(self, capsys):
        checker.parse_requirement_lines("fakelib==1.0;python_version<'3.0'\n")
        assert "fakelib" in capsys.readouterr().err
