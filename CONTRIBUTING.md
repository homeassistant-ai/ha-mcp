# Contributing to Home Assistant MCP Server

Thank you for your interest in contributing!

## 🚀 Quick Start

1. **Fork and clone** the repository
2. **Install**: `uv sync --group dev`. Two of Home Assistant's integration requirements build from source, so this needs a C++ compiler (`g++` on Debian and Ubuntu, the Xcode command-line tools on macOS).
3. **Install hooks**: `uv run lefthook install`
4. **Test**: `uv run pytest tests/src/e2e/ -n2 --dist loadscope -v` (requires Docker; the [test commands](docs/agents/development.md#test-commands) list what else the host needs)
5. **Make changes** and commit
6. **Run CI on your fork**: see [Before you open a pull request](#before-you-open-a-pull-request)
7. **Open Pull Request**

## Before you open a pull request

GitHub waits for a maintainer to approve CI runs on your first pull request. Get CI green on your fork first, so a run that fails does not take a maintainer's time:

1. Install the commit hooks once: `uv run lefthook install`. After that, every commit runs lint, the type checks and the unit tests on your machine. When they say that the installed Core is too old, [install the one they need](docs/agents/development.md#test-commands).
2. Turn on Actions in your fork: open its **Actions** tab and enable workflows.
3. Run the PR workflow on your branch: `gh workflow run pr.yml --repo <you>/ha-mcp --ref <branch>`, or **Actions > PR Validation Pipeline > Run workflow**. Do this again after every push.

On a first pull request, a `Fork CI` status shows on your latest commit, and the `needs fork CI` label and a bot comment stay until the checks the comment lists pass on your fork for that commit. The gate looks again on every push and about every hour.

## Local stdio support

Local stdio (the client-launched server with a separate settings UI) is deprecated and unsupported. Maintainers may decline changes specific to this mode. A Local stdio regression alone does not block a release. Its own files are frozen: `tests/src/unit/local_stdio_frozen.json` lists them with their hashes, and a unit test fails when one changes. Change one only when a change to supported code would break it otherwise, and put its new hash in the list in the same pull request. Docker, the PyPI packages and standalone Python HTTP server, the embedded integration, the Home Assistant app (add-on), and client connections through `mcp-remote` remain supported.

## 🧪 Testing

See **[tests/README.md](tests/README.md)**. To try a branch against a live, throwaway Home Assistant (Docker or HAOS) from your fork, see **[docs/dev-ha-env.md](docs/dev-ha-env.md)**.

Follow the [repository testing policy](AGENTS.md#testing-and-verification) and
[live-review procedure](docs/agents/github-workflow.md#live-testing-in-pr-reviews)
when preparing a PR's Testing section and reviewing its evidence.

## 🛠️ Development

**Setup:**
```bash
cp .env.example .env    # Edit with your HA details
uv sync --group dev
uv run lefthook install    # Install git hooks
uv run playwright install chromium  # Browser for the viewport tests, skipped without it
```

**Code quality:**
```bash
uv run ruff format src/ tests/     # Format
uv run ruff check --fix src/ tests/ # Lint
uv run mypy src/                   # Type check
uv run mypy tests/src/unit/ tests/addon/  # Type check the unit and app tests
uv run ast-grep scan --error       # AST lint (error handling patterns)
uv run python scripts/error_wording.py  # No decision by an error's wording
```

On every commit, hooks run `ruff check --fix` (lint), `ast-grep scan` (AST lint), `mypy` (type check), and unit tests in parallel via [lefthook](https://github.com/evilmartians/lefthook). When a commit changes files under `scripts/` or `.github/`, Markdown files, or locale and translation files, and no other Python file, they run the CI tests in `tests/src/unit/ci/` instead of the whole unit suite; when settings UI, consent form or site files change, they run the JSDOM-based UI tests. Both are skipped when another Python file or `pyproject.toml` is staged, because the whole unit suite then runs and includes them. On pull requests the **Fast Checks** CI job re-runs the lint, AST lint and type checks, plus `ruff format --check` on changed Python files, the `uv.lock` sync check, the HA-core constraint-alignment check, the docs-size check, the check that no test is exempted from the real-Core checks, the check that no public name is used only by the tests, the check that no test reaches a private name through a string, the check that no test stands in for a real integration under its name, the check that no production code decides by the wording of an error, the check that no new handwritten copy of a Home Assistant rule or thrown-away Home Assistant answer lands (a pull request that changes a file with copies still listed for conversion fails until it converts them, listed thrown-away answers excepted; see [Code quality](docs/agents/development.md#code-quality)), and HACS and Hassfest validation. Unit tests run in the separate **Unit Tests** job.

## 🔄 Migrating from pre-commit to lefthook

If you had pre-commit installed from a previous checkout:

```bash
uv run pre-commit uninstall
uv sync --group dev
uv run lefthook install --reset-hooks-path
```

## 📋 Guidelines

- **Code**: Follow existing patterns, add type hints (under `tests/` only the Home Assistant fixtures a unit test takes need them), test new features
- **Docs**: Update README.md for user-facing changes
- **PRs**: Use the template, ensure tests pass
- **Bot reviews**: Address every CodeRabbit finding, inline and top-level.
  CodeRabbit nests some findings (Outside diff range, Nitpick) inside
  collapsed sections of its review bodies rather than inline threads — read
  the full bodies. See the [GitHub workflow reference](docs/agents/github-workflow.md#review-comments) for the sweep
- **Translations**: A new language is two catalogs you write; the rest is
  generated. Read `src/ha_mcp/settings_ui/locales/README.md` first. Changing an
  English string owes no translations — the post-merge locale-sync workflow
  machine-fills them daily, and its verification rejects a catalog left
  byte-identical to English

## 💤 Abandoned PRs

If a maintainer requests changes or an update on a PR and there is no response or
activity from the author for **7 days**, a maintainer may, at their discretion,
take over the PR (push to it or supersede it) or close it.

- An automated reminder is posted on the PR after 4 and 6 days without a response.
- Any activity from the author (a comment is enough) resets the clock.
- This is a guideline, not a hard rule — maintainers may leave a PR open longer
  when the situation warrants it.

## 🏗️ Stuck?

- Open an [Issue](../../issues). Bug and agent-behavior reports need the whole report the `ha_report_issue` tool generates, run in the session where the problem happened, or a `### Why there is no ha_report_issue report` section saying why there is none ("N/A" is accepted). Without either, the issue is labeled `missing bug report output` and closed after 24 hours. If a maintainer applies `missing bug report output (Override)`, add the generated report to the issue or a comment within 24 hours to keep it open. Adding it after automatic closure reopens the issue. For a feature request, ask your agent to do what you want first and run the tool when it cannot: the report helps find gaps.
- See **[AGENTS.md](AGENTS.md)** for additional tips.

Thank you for contributing! 🎉
