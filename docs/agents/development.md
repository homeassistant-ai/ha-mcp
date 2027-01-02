# Development reference

Read this document when setting up the repository, running the server, choosing
verification commands, researching Home Assistant APIs, or orienting yourself
in the architecture. Behavioral rules about when testing is required remain in
[`AGENTS.md`](../../AGENTS.md); test implementation details live in
[`tests/AGENTS.md`](../../tests/AGENTS.md).

## External documentation

| Resource | Use |
|---|---|
| [Home Assistant REST API](https://developers.home-assistant.io/docs/api/rest) | Entity states, services, and configuration. |
| [Home Assistant WebSocket API](https://developers.home-assistant.io/docs/api/websocket) | Events, subscriptions, and in-process commands. |
| [Home Assistant Core](https://github.com/home-assistant/core) | Undocumented or version-specific behavior. |
| [Home Assistant app development](https://developers.home-assistant.io/docs/apps) | App packaging and configuration. |
| [FastMCP](https://gofastmcp.com/getting-started/welcome) | MCP server framework. |
| [Model Context Protocol](https://modelcontextprotocol.io/docs) | Protocol semantics. |

Prefer current primary sources. When local behavior depends on an undocumented
Home Assistant detail, verify it against the exact upstream source or a focused
runtime test rather than relying on memory.

## Setup and server commands

```bash
uv sync --group dev
uv run playwright install chromium  # Browser for the viewport tests, skipped without it
cp .env.example .env
uv run ha-mcp-web
```

`ha-mcp-web` runs HTTP mode and serves the settings UI at
`http://localhost:8086/mcp/settings`. Settings UI details are in
[`src/ha_mcp/settings_ui/AGENTS.md`](../../src/ha_mcp/settings_ui/AGENTS.md).

The repository-root checkout is where `master` is kept; feature work goes in
`worktree/` per the root `AGENTS.md`, and `git worktree prune` removes stale
worktree references.

## Test commands

E2E tests live in `tests/src/e2e/` (not `tests/e2e/`), use testcontainers,
and require a running Docker daemon. Launch them from `tests/` so pytest
loads the correct `conftest.py`. Unit tests in `tests/src/unit/` do not use
Docker. Each E2E session first has the pinned Core write its recorder
database (`tests/src/recorder_seed.py`), so start the suite where Core runs
(Linux, macOS or WSL) on a Python whose SQLite is 3.40.1 or newer; uv's
managed Python has one.

For a fork branch, dispatch `gh workflow run pr.yml --repo OWNER/FORK --ref BRANCH`;
for targeted HAOS tests, use `haos-e2e-tests.yml` instead with
`-f pytest_paths=PATH -f pytest_args=ARGS`.

```bash
# Full E2E suite. Use only before claiming the full suite passes.
(cd tests && uv run pytest src/e2e/ -n2 --dist loadscope -v --tb=short)

# One relevant E2E file.
(cd tests && uv run pytest src/e2e/workflows/automation/test_lifecycle.py -v)

# Unit suite, parallel as in CI.
(cd tests && uv run pytest src/unit/ -n auto --dist worksteal --tb=short)

# Interactive isolated Home Assistant environment.
uv run hamcp-test-env
uv run hamcp-test-env --no-interactive
```

Git holds none of the component's bundle but `wheels.json`, `core-js.json`
and `linkedom.json`: the dependency wheels, `bundle/core-js.js`,
`bundle/linkedom.js`, `bundle/server.whl` and `private-imports.zip` are
ignored. The E2E
session builds them from the checkout when it starts. A unit run does not:
before unit tests that load the embedded server or check dashboard cards, run
`uv run python scripts/bundle_component.py --check --archives build`, as CI
does. It downloads the wheels, core-js and linkedom and builds the two
archives. Run it again after changing `src/ha_mcp` or `wheels.json`: a unit
test that uses the bundled server from an older build fails at teardown and
names the command (`tests/stale_bundle_guard.py`).

While the `hacs.json` minimum is a beta newer than the pinned Core, the unit
tests, mypy and the commit hooks that run them need that beta. Install it after
`uv sync` and keep `uv run`, which would put the pinned Core back, from syncing:

```bash
uv run --no-sync python scripts/install_test_core.py
export UV_NO_SYNC=1  # In the shell you test and commit from.
```

Locally, `-n2` limits the number of simultaneous Home Assistant containers;
more workers usually add memory pressure without proportional speed. CI uses
`-n3`, a value tuned for CI's 2-vCPU, 15 GB runners. The unit
tests take more than 25 minutes serial, so run them in parallel as shown.
CI runs them on two runners: each
takes its share by test id from `UNIT_TEST_SHARD` (`1/2`, `2/2`;
`tests/src/unit/_shards.py`), and the required `Unit Tests` check passes when
both did. The beta Core unit job is split the same way.
Pytest reports the full failure set by default, collection errors included:
`pyproject.toml` sets `--continue-on-collection-errors`, so a module that
fails to import does not end the run. Pass `-x` to stop a focused run at its
first failure.

The external-server testcontainer lane preinstalls a component's manifest
requirements before Home Assistant's `/init`; the embedded lane leaves them
to Core. A release from before the bundle still pins packages, so a slow PyPI
window can outlast the API-ready budget. Two opt-in variables make that
survivable on a slow host or network:

- `HA_E2E_PIP_CACHE=<dir>` binds that host directory over the image's pip cache
  (`/root/.cache/pip`) and lets the preinstalls cache wheels, so later runs skip
  the downloads. The image's `/etc/pip.conf` sets `no-cache-dir = false`, which
  pip treats as "no cache" whatever the value, so the lanes pass `--cache-dir`
  explicitly; pip also only caches into a directory owned by uid 0 when it runs
  as root, so the entrypoint claims the mount for pip and hands it back to the
  host user when the installs finish, whether or not they succeed. CI leaves it
  unset: a hosted runner downloads the same wheel tree in a couple of seconds,
  so the cache would not pay for the wiring there.
- `HA_E2E_READY_TIMEOUT=<seconds>` overrides the API-ready budget for both
  testcontainer lanes (480 s embedded, 60 s plain container). A value that is
  not a positive whole number of seconds fails the run instead of silently
  falling back to the budget it was meant to escape. CI leaves it unset: its
  runners are not the slow case this knob exists for.

A separate opt-in variable covers containerized pytest runs rather than boot
time:

- `HA_E2E_BASE_HOST=<host>` replaces `localhost` in the testcontainer URL. Set
  it when pytest runs inside a container and the sibling testcontainer is
  reachable through the Docker host address (typically the bridge gateway), not
  the test process's localhost. Only the host changes; the port is the one
  testcontainers resolves for its connection mode. CI leaves it unset.

`E2E_BACKEND=embedded` runs the session on the embedded backend: one Home
Assistant container with the checkout's wheel installed and the in-process
server entry seeded. It exercises in-process behaviour, a Core restart
included, on the local machine; the fork routes above (`pr.yml` on a fork
branch, or the [live dev environment](../dev-ha-env.md)) do the same on GitHub
runners. Either is fine:

```bash
(cd tests && E2E_BACKEND=embedded uv run pytest src/e2e/workflows/embedded/<file> -n0 -v)
```

The in-process server reads its feature flags from `_EMBEDDED_FEATURE_FLAGS` in
`tests/src/e2e/_conftest_embedded.py`, not from pytest's environment, so a flag
that list does not seed (such as `enable_code_mode`) needs a local edit there.
A test reaches the server at `ha_container_with_fresh_config["embedded_webhook_url"]`
over Streamable HTTP; after a Core restart it waits with
`_wait_for_embedded_webhook_ready`.

Do not set `HOMEASSISTANT_URL` manually before testcontainer E2E tests.
`tests/.env.test` contains placeholders, and the fixture supplies the real
URL dynamically. The shared token is in `tests/test_constants.py`.

## Code quality

```bash
uv run ruff format src/ tests/
uv run ruff check src/ tests/ --fix
uv run mypy src/
uv run mypy tests/src/unit/ tests/addon/
uv run ast-grep scan --error
uv run python scripts/error_wording.py
```

The unit and app test trees carry extra checks that keep a test on real Home
Assistant Core: the ast-grep rules in `rules/`, ruff's `SLF001` (their own `ruff.toml`)
and the mypy run above. [`tests/AGENTS.md`](../../tests/AGENTS.md#unit-tests-run-on-real-home-assistant-core)
owns these rules; every grandfather list is empty.

`scripts/error_wording.py` enforces the
[native contracts](native-core-contracts.md#decide-on-the-code-not-the-wording)
rule on deciding by an error's wording.

C901 complexity is capped at 10 repository-wide with no per-file exemptions;
issue #925 removed the grandfathered list, so extract helpers instead of
adding a `C901` per-file ignore. Lefthook runs `ruff --fix` on commit with
`stage_fixed`; that can remove a newly added but not-yet-used import from
non-`__init__` modules. Add an import and its first use in the same change or
the hook may strip it without a separate Ruff invocation.

Source files are capped at 1,000 lines by `scripts/module_size_ratchet.py`,
which the commit hook and Fast Checks run. Files that were already larger
are listed with their line count in
`tests/src/unit/module_size_baseline.json`; a listed file may shrink but not
grow, so a file that grew has to be split. Vendored trees, test fixtures and
the stable webhook-proxy copy are not counted.

Do not edit either of these two baselines in a pull request: nearly every
change to a listed file would rewrite the same shared file, and those edits
conflict with each other. A shrunk or deleted file, or an edited copy, passes the
checks as it is; after the merge, `sync-ratchet-baselines.yml` updates the
baselines on `master` with `python scripts/module_size_ratchet.py`, which only
lowers or drops entries, and `python scripts/duplicate_code_ratchet.py`, which
rewrites its baseline only when no group gained a copy. Neither accepts
growth. Lowering an entry by hand remains possible as a maintainer escape
hatch; the checks below reject only a raised entry or a new copy. The lefthook
pre-commit hook runs both commands with `--staged --check`, which reports
violations in the staged content without writing a baseline.

Moving a file listed in `module_size_baseline.json` is the one edit a pull
request makes to it: rename the file's entry to the new path and keep its
count. The base check follows git's rename detection, so the entry still
counts as the old one, and the moved file may not grow past it.

Never raise or add a baseline entry by hand. The `Fast Checks` job compares
each baseline with the one in the base commit the pull request was merged
with, and fails when an entry was raised or added, or a group of copies was
listed that the base does not allow. It also checks the files against the
baselines the sync would write from that base, so an entry the sync has not
lowered yet cannot let its file grow back, and a removed copy's group cannot
take a new one.

`scripts/duplicate_code_ratchet.py` (in the commit hook and Fast Checks) fails
when a Python function or class has the same code as another one: the same
after docstrings, decorators, type hints and names are dropped, with at least
two statements. Import the existing definition instead of copying it. Closures
are not compared on their own, and a file with the same bytes as another counts
once, because that is how the server and the component share code
(`dashboard_patch.py`); such a file needs a test that the copies match. Copies
that already existed are listed in
`tests/src/unit/duplicate_code_baseline.json`. Removing, moving or editing a
listed copy passes without a baseline edit; the post-merge sync rewrites it.
`python scripts/duplicate_code_ratchet.py` refuses to write the baseline while
a group has a new copy, so it cannot accept one.

`scripts/native_contract_ratchet.py` (in the commit hook and Fast Checks)
fails a new or edited handwritten copy of a Home Assistant rule in
`src/ha_mcp` or the component (#2632). `scripts/native_contract_scan.py` finds
seven kinds:

- `core-value`: a value from one of Core's vocabularies, read from the
  installed Core, compared with the key it is kept under; a Core key such as
  `disabled_by` tested against None; or a set, list, tuple or `Literal` made
  only of one vocabulary's values, registry entry, storage collection and
  automation or script config fields included.
- `string-list`: a string-collection constant in the tool, client or
  component code.
- `refusal`: an error the server raises itself for input it judges invalid
  (`create_validation_error`, an input code such as `VALIDATION_*` or
  `ENTITY_INVALID_ID`, or `vol.Invalid` / `ServiceValidationError` with a text
  of its own).
- `judged-read`: an `if` that compares the input with something the function
  read from an `await` and then refuses it, itself or through a function of the
  same file; `ENTITY_NOT_FOUND` and `RESOURCE_NOT_FOUND` count here too. An
  awaited plain function counts as a read only when an argument's name contains
  `client` or ends in `hass`. The list may be Home Assistant's, but the verdict is the server's; what Home Assistant judges itself is sent and
  its answer passed on. It is a separate finding from the refusal, so its
  exception says why Home Assistant cannot give the verdict.
- `result-prose`: text written into a result's `error`, `warning(s)`,
  `hint(s)`, `message` or `note(s)`, or as the message of an error the server
  or component builds or raises (`ToolError`, `HomeAssistantError`,
  `send_error`). A hint or pointer beside Core's own answer is fine; prose is a
  copy when it hides or replaces that answer, or states Home Assistant
  behaviour that was not read from Home Assistant.
- `frontend-internals`: component code tied to how the frontend is written
  inside: JavaScript of ours with a private `._member`, or a call by the name
  of one of the `FrontendBuild` methods #2632 removed, which read the minified
  source or ran a piece of it (`module_body`, `export_where`,
  `export_definitions`, `run_expression`).
- `discarded-reply`: an awaited call that stands as a statement of its own, so
  Home Assistant's answer is thrown away: `run_ws_command`, `send_command` or
  `call_service` on any object, or another public method of an object whose
  name contains `client`, except its close and release calls
  (`scripts/discarded_reply.py`). It also matches a call Home Assistant answers
  with nothing and one sent only to see whether it is refused; those have no
  answer to return and may be exceptions. Only `src/ha_mcp/tools/`,
  `src/ha_mcp/client/` and the component are read, and an answer that is kept
  and then left out of the result is not found.

Copies in the frozen no-component routes are listed by file in
`tests/src/unit/native_contract_baseline.json`, marked `frozen`. An entry
without that mark, which only `--rebaseline` (below) adds, is left to replace
with what Core serves through the component. Each entry is keyed by its file,
the definition around it and its exact expression, so a listed copy can be
removed but not edited or moved to another definition or file, and a pull
request that changes a file fails until it has converted every entry listed for
that file; files it does not change keep theirs. A listed `discarded-reply` is
the exception: it stays when other code in its file changes, and fails only
when the call itself is edited or moved. Copies in a `no_component_only` function, or in a function or class the exceptions file
lists under `frozen_routes` (with the call path that shows it serves only
installations without the component), are marked `frozen`: those routes keep
what they have and need no conversion, but a new copy in them fails.

`tests/src/unit/native_contract_exceptions.yml` keeps the matches that are
HA-MCP's own vocabulary or policy, that pass on or disclose what Core sent, or
that are calls with no answer to return (see `discarded-reply`), one expression
per entry with a one-line reason. An entry is for what is verified on a live Home Assistant and has to be written by hand; a maintainer
approves each one before it is added. A match that guards a case no real
client or installation reaches is deleted with its test, never listed. Editing
a kept expression needs a fresh entry, an entry that matches nothing fails, and
the check names every exception a pull request adds so the review can see it. Where Core has
the list a tool scopes itself by (`trace.websocket_api.TRACE_DOMAINS`, the
config sections), the scope is read from Core, not kept. A new tool that needs
a scope HA-MCP already keeps imports that constant instead of retyping it, so
only a scope of its own becomes a new reviewed entry.

The baseline is synced after a merge like the module-size and duplicate-code
baselines and is never edited by hand. When a pull request changes the scan
or the Core version (`uv.lock`) and so matches code already on `master`, it
runs `python scripts/native_contract_ratchet.py --rebaseline`; `--base`
accepts only those added entries.

`scripts/native_command_coverage.py` reports the opposite gap: what Home
Assistant offers and no dedicated tool sends (#2632). It reads Core's WebSocket
commands from the installed Core, the installed frontend's calls from its
build and Supervisor's routes from its published source, and follows the
commands and Supervisor requests in the tools' source through constants,
f-strings and callers. Commands named by a tool's caller (`ha_call_service` with
`ws_command`, Code Mode, the integration command bridge) do not count.
`tests/src/unit/native_command_gaps.yml` lists the rest: `omitted` groups are
left out on purpose, each with a one-line reason; `open` groups are capabilities
no tool offers, and that list only shrinks. `native-command-coverage.yml` writes
the report to its job summary every week and fails on no gap; it is not a
pull-request check. A tool that covers a listed command removes its entry.

`BLE001` (a handler that catches `Exception` without re-raising it or logging
its traceback) is enabled. Each handler that existed before carries
`# noqa: BLE001`. Do not add that comment to a new handler: catch the specific
exception, re-raise, or log with `logger.exception(...)` or `exc_info=True`.
One case may add it: a tool-boundary handler that ends in
`exception_to_structured_error(exc, ...)` or
`raise_tool_error(create_error_response(...))`. Those calls raise a
`ToolError` for the agent, which ruff cannot see. With `raise_error=False`,
`exception_to_structured_error` returns the payload instead and the handler
needs a real fix.
Logging only the message does not satisfy the rule. `RUF100` fails a `noqa`
that is no longer needed. The two webhook-proxy `start.py` files are exempt
through `per-file-ignores` in `pyproject.toml` and carry no `noqa`.

`PLR0915` caps a function at 50 statements. Functions that were already longer
carry `# noqa: PLR0915` on their `def` line. Do not add that comment to a new
function: extract helpers. `RUF100` fails the `noqa` once the function is short
enough.

## Docker

The image's default command is the deprecated Local stdio server; run
`ha-mcp-web` instead. For a same-host client, bind only loopback:

```bash
docker run -d -p 127.0.0.1:8086:8086 \
  -e HOMEASSISTANT_URL=... -e HOMEASSISTANT_TOKEN=... \
  ghcr.io/homeassistant-ai/ha-mcp:latest ha-mcp-web
```
Connect a same-host client to `http://127.0.0.1:8086/mcp`; the default
`MCP_SECRET_PATH` supplies that `/mcp` suffix.

A LAN-reachable listener needs an unguessable MCP path configured in both the
server and client:

```bash
MCP_SECRET="/private_$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
echo "MCP_SECRET_PATH=$MCP_SECRET"
docker run -d -p 8086:8086 \
  -e HOMEASSISTANT_URL=... -e HOMEASSISTANT_TOKEN=... \
  -e MCP_SECRET_PATH="$MCP_SECRET" \
  ghcr.io/homeassistant-ai/ha-mcp:latest ha-mcp-web
```

Read [`SECURITY.md`](../../SECURITY.md) before changing authentication,
network binding, ingress, or proxy behavior.

## Architecture

The stable architectural map is:

```text
src/ha_mcp/
├── server.py                    FastMCP server and lifecycle
├── server_skills.py             Skill resources and the ha_get_skill_guide tool
├── server_instructions.py       Initialize instructions: skills, notices, owner text
├── __main__.py                  CLI and transport entrypoints
├── config.py                    Settings singleton, embedded connection, re-exports
├── config_settings.py           Settings model and .env loading; one declaration per setting
├── config_meta.py               Setting metadata: UI surface, app option, range, restart
├── config_registry.py           Registries and bounds derived from the metadata
├── config_overrides.py          Feature-flag and advanced override loader
├── config_backup.py             Auto-backup override loader
├── errors.py                    Structured error contract
├── backup_manager.py            BackupManager and its per-client singleton
├── backup_engine/               Capture, storage and restore parts of BackupManager
├── client/                      REST and WebSocket clients
│   └── rest/                    Parts of HomeAssistantClient, one per API area
├── auth/                        OAuth provider and consent UI
├── tools/
│   ├── registry.py              Lazy tool discovery
│   ├── tools_*.py               Domain tool modules
│   ├── smart_search/            Search service layer
│   ├── service_calls.py         Service calls through Core's own tool
│   ├── ws_waiters.py            WebSocket-event-driven wait helpers
│   ├── config_write_helpers.py  Helpers shared by the config set tools
│   ├── diagnostics_helpers.py   Integration diagnostics fetch and pagination
│   ├── coercion.py              Tool parameter coercion and parsing
│   ├── response_helpers.py      Response projection, pagination, timestamps
│   └── util_helpers.py          Shared tool utilities
├── settings_ui/                 Web settings interface
├── transforms/                  Shared tool categorization/transforms
├── utils/                       Data paths, sandboxing, hashing, telemetry
└── resources/                   Bundled runtime resources
```

Use the live tree for filenames and counts; this map describes responsibilities,
not an exhaustive inventory.
Concrete owners worth preserving in the map are
`tools/best_practice_checker.py`, `utils/fuzzy_search.py`,
`utils/skill_loader.py`, `utils/python_sandbox.py`, and
`utils/kill_signal_diagnostics.py`.
`tools/stored_items.py` reads and writes automations, scripts and scenes through
Core's config editor, whose `config_version` is their `config_hash`.
`utils/config_hash.py` is the shared optimistic-locking implementation for
dashboard and energy configuration, and for those three where Core's editor
cannot be reached.

Registry label updates follow the shared [concurrency strategy](../registry-label-concurrency.md).

Key patterns:

- The registry discovers `tools_*.py` modules and `register_*_tools()`
  functions; adding a module needs no manual central registration.
- Server, client, and tools initialize lazily.
- Shared business logic belongs in service modules such as `smart_search/`
  and `service_calls.py`, not duplicated across tool wrappers.
- State-changing service calls report the states Home Assistant wrote for them.
- Tools wait for logical completion when a completion signal exists.

The canonical MCP coding rules are in
[`.gemini/styleguide.md`](../../.gemini/styleguide.md).

## Terminology: apps, not add-ons

Home Assistant 2026.2 renamed add-ons to apps. In user- or agent-facing text,
write **app (add-on)** on first mention and **app** afterwards. Do not use the
retired term alone.

Identifiers are not automatically exempt. Check the current upstream contract:

- The current container prefix is `app_`; `addon_` remains a legacy fallback.
  `tests/src/haos_runtime.py` discovers the live name from Docker instead of
  assuming either prefix.
- The established REST surface remains under `/addons/...`.
- `/v2/apps` is mounted only when the `supervisor_v2_api` feature flag is
  enabled. It was added in 2026-04 with v1 retained for compatibility, is
  absent from older/default Supervisors, and returns `apps` where v1 returns
  `addons`.
- The developer documentation redirects from `/docs/add-ons` to `/docs/apps`.

Old spelling remains correct for app slugs, the `addon` issue label,
`homeassistant-addon*/` paths, the internal `deployment_mode="addon"`
value, and literal historical UI labels in compatibility notes.

## API research

Search Home Assistant Core without cloning the 500 MB+ repository. Use
`gh search code` or the contents API:

```bash
gh search code "use_blueprint" --repo home-assistant/core \
  path:tests --json path --limit 10

gh api /repos/home-assistant/core/contents/homeassistant/components/automation/config.py \
  --jq '.content' | base64 -d
```

Record the upstream revision when a conclusion is version-sensitive.
