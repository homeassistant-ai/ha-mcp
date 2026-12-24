# Test Infrastructure and Rules

## Custom Component (ha_mcp_tools)

- Component is installed into the Docker container by `_install_custom_component` in `src/e2e/_conftest_seed.py`
- HA's `call_service(return_response=True)` wraps results in `{"changed_states": [], "service_response": {...}}`. Most tools unwrap it with `unwrap_service_response()` (`src/ha_mcp/tools/util_helpers.py`); without the component, `ha_call_service` instead *splits* it, projecting `changed_states` into `result` and surfacing `service_response` once at the top level (issue #2085)
- `hass.async_add_executor_job` only passes positional args — use `lambda:` wrappers for calls needing kwargs (e.g., `mkdir(parents=True, exist_ok=True)`)
- HA Docker image uses `annotatedyaml` (PyYAML wrapper), NOT `ruamel.yaml` — `ha_mcp_tools` ships ruamel in its bundle (its manifest declares no requirements)
- Feature flags (`ENABLE_YAML_CONFIG_EDITING`, `HAMCP_ENABLE_FILESYSTEM_TOOLS`) are set in `ha_container_with_fresh_config` fixture

## Backend Lanes and How to Gate a Test

The suite runs on several backends, and a test that only makes sense on some
of them is gated by a marker rather than a runtime `skip`. The markers and
their exact skip conditions are defined in
`src/e2e/_conftest_collection.py::pytest_collection_modifyitems` — read that docstring
before adding a gate:

| Marker | Runs on |
|---|---|
| `haos_only` | HAOS backends only (`HAOS_TEST_IMAGE_PATH` set). **Auto-applied** to everything under `src/e2e/haos_only/` — no marker needed there |
| `beta_haos_only` | HAOS beta-image lanes where OS/Supervisor/Core version expectations are configured. If any expectation is set, the test runs so partial configuration fails visibly |
| `container_only` | the testcontainer backend only (includes the container-embedded lane) |
| `embedded_only` | the embedded testcontainer backend only (`E2E_BACKEND=embedded`) — the one lane whose session Core runs the in-process server. Skips everywhere else, including `haos_embedded` |
| `external_only` | anywhere the server-under-test runs IN the pytest process: plain testcontainer and HAOS external. Skips stdio, inaddon, container-embedded and HAOS-embedded, which cannot be reconfigured via test-process env / monkeypatch or reach an in-process mock. The name is historical — it does NOT mean "HAOS external only" |
| `inaddon_only` | HAOS inaddon mode only (`HAOS_TEST_MODE=inaddon`), where `is_running_in_addon()` paths are live |
| `haos_stdio_only` | HAOS stdio mode only (`HAOS_TEST_MODE=stdio`), where the installed `ha-mcp` command is exercised through a real subprocess transport |
| `haos_embedded_only` | HAOS embedded mode only (`HAOS_TEST_MODE=embedded`), where the in-process server shares Home Assistant's process and event loop — for tests whose subject is that shared loop (#2357). Skips every other lane at collection, so no VM boots just to skip |
| `not_on_embedded` / `not_on_haos_embedded` | everywhere except that lane, for tests the lane's own session backend already covers |
| `requires_tools_entry` | every lane EXCEPT whole-run no-tools lanes (`E2E_NO_TOOLS_ENTRY=1`), where the File & YAML Tools entry is absent (#2292); on combined lanes, after installation |
| `no_tools_only` | whole-run no-tools lanes, and the first phase of combined lanes — the mirror of `requires_tools_entry` |
| `requires_component_surface` | needs an active component entry (`src/e2e/utilities/topology.py::component_surface_available`); on combined lanes, before installation where an embedded server entry already provides it and after installation elsewhere; skips on whole-run lanes without it |
| `component_topology` | tests whose assertions exercise different component and fallback behavior; both states on combined lanes without an embedded server entry (container external, HAOS app), once on embedded lanes, whose server already provides the shared surface |
| `installs_component_surface` | tests that enable a shared component entry themselves; run only after the absent phase in combined lanes, and after every other test on a worker in whole-run no-tools sessions |

Pick the marker by what the test *needs*, not by where it happens to pass:
`external_only` is about needing an in-process server you can reconfigure,
`inaddon_only` about needing the app (add-on) supervisor context. Read the skip
expressions, not the summary docstring: `external_only` does not mean
"HAOS external only".

A marker-gated test changes the per-lane skip counts that
`tests/src/e2e/basic/test_backend_dispatch_smoke.py` caps. Record the
increments in a new `tests/src/e2e/basic/skip_ceiling/pr<N>.json` fragment
(`{"reason": ..., "deltas": {lane: n}}`) rather than editing
`_SKIP_CEILING_BASELINE`; fragments from different PRs never conflict. Re-pin
the baseline only from a CI observation, deleting the fragments it absorbs.

**Two different things share the `ha_mcp_tools` name — don't conflate them:**

- **The File & YAML Tools entry** provides the privileged filesystem and YAML
  services. It is absent while `E2E_NO_TOOLS_ENTRY=1`; combined lanes add it
  after their initial coverage, while ordinary lanes seed it before boot. A test that
  relies on tools-entry behaviour must carry `requires_tools_entry`.
  A shared-component requirement uses `requires_component_surface`; a test
  with assertions for both component and fallback behavior uses
  `component_topology`. For example, a config entry's `unique_id` is available
  through the component but not through Home Assistant's native API.
  Consequence for `ha_search`: a query-driven call is served by the component's
  in-process scan, not the legacy REST path, so a test written for legacy-only
  behaviour passes *vacuously*. This holds when `search_types` names
  `"dashboard"`: the component serves the surfaces its search command
  has while the dashboards leg serves that bucket, merged server-side
  (#2289). The component also serves queryless
  listings, location filters, and result windows above 500, so an oversized
  limit does not select the legacy route.
  Test legacy internals directly with the live `ha_client` when the contract
  under test is specific to that implementation (the reference-graph E2E
  does this). A dashboard-only old-schema request still uses its own
  orchestration because no component search surfaces remain after splitting.

- **The in-process "server" config entry** of that same component (#1527) is
  the embedded backend only, seeded separately. That one IS lane-specific.

In production the component is optional (it ships via the Marketplace), so server code
reading component-only data must degrade honestly for installs without it.

## Combined PR lanes (`E2E_COMBINE_TOPOLOGIES=1`)

The x64 container external and embedded jobs and the HAOS app and embedded
jobs reuse each worker's HA instance across two ordered phases. They boot
without File & YAML Tools and run the general suite first. Then they add the
tools entry through its config flow, restart Core, recreate the test clients,
and run only the tests that need the newly available capabilities:

- `requires_tools_entry` runs after installation.
- `installs_component_surface` also runs afterwards, so tests that enable the
  embedded server cannot change later absent-component expectations.
- `requires_component_surface` runs before installation on embedded backends,
  whose server entry already provides that surface, and afterwards on the
  container external and HAOS app lanes.
- `component_topology` runs both before and after installation on the
  container external and HAOS app lanes; embedded backends run it once, since
  their shared surface never disappears.
- Other tests run once, before installation, including `no_tools_only`.

The external container initially has no component files. The transition copies
the checked-out component and restarts Core before opening its setup flow.
HAOS already has the component files in its image. The app is restarted after
Core so its cached absence verdict does not carry into the installed phase.

Use `--dist loadscope` (or `-n0`). The topology scheduler keeps module/class
scopes together within each phase and preserves absent-before-present order
on every worker. A crashed worker stops a combined session instead of being
replaced, because xdist would hand its absent scopes to workers that have
already installed. The skip ceiling uses the lane's component-present key,
less the `no_tools_only` tests the absent phase runs instead of skipping. Do not add an unrelated test to `component_topology` just to
make it run twice. Its assertions must cover a component-dependent branch.

Pull requests do not run a whole-run no-tools lane. For one, dispatch
`e2e-tests.yml` (its no-component and server-entry-only jobs also run on every
`master` push) or `haos-e2e-tests.yml` with `topology: without-tools`. HAOS
stdio is manual-only in `haos-e2e-stdio.yml`. ARM64, update-path and HAOS
external jobs do not combine topologies.

## No-tools lanes (`E2E_NO_TOOLS_ENTRY=1`, #2292)

`E2E_NO_TOOLS_ENTRY=1` runs without the "HA-MCP File & YAML Tools" entry,
either throughout a whole-run lane or during a combined lane's first phase.
The embedded shapes match the state most real users are in: integration
installed, second entry never added.
It is orthogonal to the backend selectors, so each backend has its own shape:

| Lane | Topology |
|---|---|
| container (`E2E_BACKEND` unset) | **no component at all** — `_install_custom_component` is skipped for `ha_mcp_tools`, so neither files nor entry exist (a combined lane copies them in at installation). A user who never installed the integration |
| container `embedded` | **server entry only** — component files are copied with `seed_entry=False` (no tools entry) and the in-process server entry is seeded as usual |
| HAOS `inaddon` | **no component** in effect — `remove_tools_entry_in_qcow2` drops the baked tools entry pre-boot, and the baked server entry stays disabled until a test enables it (`haos_only/test_embedded_server_haos.py` does, on every HAOS lane but `embedded`) |
| HAOS `embedded` | **server entry only** — same pre-boot removal, and the staged (disabled) server entry is deliberately kept |

The staging lives in `_conftest_testcontainer._prepare_testcontainer_config` (container) and
`_conftest_haos._prepare_haos_image` → `haos_runtime.remove_tools_entry_in_qcow2`
(HAOS). The qcow2 edit is offline and per-worker, like the recorder seed
staging and the Marketplace token injection, and raises rather than warning: a silent no-op would leave the
entry in place and the lane would re-test the ordinary topology while
reporting green.

Two markers gate on it, both dispatched from `pytest_collection_modifyitems`:

- `requires_tools_entry` — the test needs the entry, so it skips on these
  lanes. Applied module-wide to the filesystem / YAML suites.
- `no_tools_only` — the test pins what happens WITHOUT the entry, so it skips
  everywhere else. `src/e2e/workflows/filesystem/test_tools_entry_absent.py`
  is the module that carries it.

The server entry also registers the `ha_mcp_tools/*` WebSocket surface
(#2291), so on the two `embedded` shapes the shared
component commands answer while the privileged *services* stay gone —
that split is the whole point of the lanes, and `test_tools_entry_absent.py`
asserts both halves.

## Recorder seed

No recorder database is committed. At the start of each E2E session
`src/recorder_seed.py` has the pinned Core's own recorder write one
(`session_recorder_seed`), with states and statistics from before the session,
relative to now. Every backend boots on that file.
`src/unit/recorder_seed_generator.py` owns the span and the entities it covers,
under the unit tree's real-Core rules: to give another entity history, add it
there; do not commit rows or shift timestamps. The
[test commands](../docs/agents/development.md#test-commands) say what the
generator needs from the host.

## Where a Unit Test Goes

`tests/src/unit/` has a folder for each feature that has been sorted. A new
unit test goes in the folder of the feature it tests, whichever layer it
drives: a tool, a component command or a helper module.

| Folder | Feature |
|---|---|
| `ci/` | Anything under `scripts/` or `.github/`: a script, a workflow, an issue template, the dev environment |
| `apps/` | The app (add-on) tools: `ha_get_app` and `ha_manage_app`, and how they reach Supervisor |
| `automation/` | Automations, scripts, scenes, blueprints and their traces: the config tools, `ha_manage_blueprints`, the trace tools and the component's automation and trace commands |
| `backup/` | Backups: `src/ha_mcp/backup_*.py`, the backup tools, and the pre-write backups that other tools take |
| `dashboard/` | Dashboards and cards: the dashboard tools, `src/ha_mcp/dashboard_screenshot/` and the component's dashboard commands |
| `e2e_harness/` | The E2E harness: the `tests/src/e2e/` conftest modules and `utilities/`, `tests/src/haos_runtime.py`, `tests/src/doomed_run.py`, the HAOS image build in `tests/haos_image_build/`, the E2E session, its lanes and the recorder seed |
| `embedded/` | The in-process server: its bring-up, worker, listener, teardown, credential and access switch |
| `files/` | The File & YAML Tools entry: the file and YAML tools and the component's file and YAML services |
| `helpers/` | Helpers: `ha_config_list_helpers`, `ha_config_set_helper`, removing a helper, storage and flow helpers |
| `history/` | `ha_get_history` and the recorder and statistics reads behind it |
| `integrations/` | Config entries and their flows: the integration tools, `src/ha_mcp/tools/config_entry_flow*.py` and the component's config-entry and flow commands |
| `oauth/` | OAuth and OIDC sign-in: `ha-mcp-oauth`, `ha-mcp-oidc`, the component's OAuth views and the consent form |
| `policy/` | Tool security policies: `src/ha_mcp/policy/` |
| `radio/` | `ha_manage_radio`: Zigbee, Z-Wave, Matter and Thread |
| `redaction/` | Secret redaction under `redact_secrets`: `src/ha_mcp/redaction*.py` and what each tool hides |
| `registry/` | Entities, devices, areas, floors and labels: their tools and the component's registry and device commands |
| `search/` | `ha_search`: smart and deep search, `src/ha_mcp/tools/smart_search/` and the component's search command. Tool search (`ha_search_tools`) is not here |
| `server/` | The MCP server: how it is built and wired, startup and shutdown, HTTP transports and the listener. The in-process server's bring-up is in `embedded/` |
| `tool_search/` | Tool search: `ha_search_tools`, the categorized search proxies and their catalogs |
| `visibility/` | Hidden entities: `src/ha_mcp/visibility/` |
| `webhook_proxy/` | The Webhook Proxy app: `homeassistant-addon-webhook-proxy*/` |

These go in `tests/src/unit/` itself:

- a test whose subject is the settings page: it runs the page's script in
  JSDOM or calls a settings route, also for a feature's own tab;
- a test of a feature with no folder yet.

Some older tests of the features in the table are also still there.

A test that runs or reads a file under `scripts/` or `.github/` goes in
`ci/`, also when it checks product files against it (locale parity, the
tool docs). When a commit changes no Python file outside those two folders,
the commit hook runs `ci/` instead of the whole unit suite, so a test of them
outside `ci/` is skipped there. That run starts for a change under
`scripts/` or `.github/`, to a Markdown file (`ci/` checks every link) or to
a locale or translation file.

`src/unit/test_tests_tree_layout.py` fails when a test whose file name
belongs to a folder (`test_backup_*`, `test_dashboard_*`, ...) is left in
`tests/src/unit/` itself, or a test outside `ci/` reaches into `scripts/`
or `.github/`.

Before adding a test, search the feature's folder for one that already
covers the behaviour (Test Design Rule 3).

A helper module (`_name.py`) sits in the folder of the tests that import
it. A helper imported from more than one folder stays in `tests/src/unit/`,
and tests in a folder import it as `from .._name import ...`. A new folder
needs an empty `__init__.py`; a path built from `__file__` needs one more
`parents[...]` level inside it.

## Unit Tests Run on Real Home Assistant Core

`tests/src/unit/` and `tests/addon/` import Core from the dev group
(`homeassistant`, pinned with `pytest-homeassistant` to the e2e image's Core)
and run under Core's own test plugin, which their `conftest.py` loads; its
entry point is blocked in `pyproject.toml`, so E2E sessions never load it.
Test code that drives Core lives in one of these two trees, the only ones the
checks below scan. A new directory under `tests/` goes inside a tree CI runs in
full (`src/unit`, `src/e2e`, `addon`, `uat`); anywhere else CI would ignore it,
and `src/unit/test_tests_tree_layout.py` fails.

The one exception is `src/manual_stdio/`: the deprecated Local stdio tests,
frozen as they stood at the deprecation and kept for reference only. They are
not meant to be run or modified. No pull-request job runs them and none of the
checks below scan them, so they may go stale; `stdio-unit-tests.yml` can still
run them on manual dispatch. `test_tests_tree_layout.py` fails when a file
there is added or changed: a new test goes in `src/unit`. The same test freezes
the other files that only Local stdio uses; `src/unit/local_stdio_frozen.json`
lists them all, and [CONTRIBUTING.md](../CONTRIBUTING.md#local-stdio-support)
says when one may change.

A test never writes its own Home Assistant. A hand-made one asserts against a
guess of what Core does, and such guesses have shipped bugs (#2752):

- No stand-in for `hass`, a registry, a registry entry, a state, a config
  entry, a WebSocket connection, an entity, a store or any other Core object.
  Use the plugin's `hass` fixture, `MockConfigEntry`, the registry fixtures
  (`entity_registry`, `device_registry`, `area_registry`, ...),
  `hass.states.async_set`, `async_setup_component`, and `hass_ws_client`
  (`component_ws` in `src/unit/conftest.py` registers the `ha_mcp_tools/*`
  commands on it). An entity of an entity integration (`camera`, `todo`, ...)
  is a subclass of that integration's entity class registered with Core's
  `setup_test_component_platform`, as Core's own tests do: the integration
  under test is still Core's, and the platform is the device below it.
- No stand-in module: nothing but the imported module in `sys.modules` for
  `homeassistant.*`, `aiohttp`, `voluptuous` or `yarl`.
- Config entries are set up by Core (`hass.config_entries.async_setup`), which
  loads this repository's `custom_components/ha_mcp_tools` like any custom
  integration; `src/unit/_server_entry.py` adds a server entry whose server is
  replaced.
- No hand-written reply. What Core answers over REST or WebSocket (a state, a
  registry row, a command result, an error reply) comes from Core in the test,
  never from a dict typed into the test, a mocked client method or a fake
  client class. A tool test takes `core_client` (`src/unit/_core_client.py`): the
  server's own client connected to the real `hass`. The test sets Core up
  (`hass.states.async_set`, `async_setup_component`, a registry fixture, a
  config entry) and asserts on the tool's result. A WebSocket command and its
  reply come from the integration that owns it, never from a command the test
  registers: where the integration talks to a device or a service, only what
  is below its library is replaced, as Core's own tests replace it (Core's test
  kit for the integration, `aioclient_mock` for the HTTP API it calls). A test
  may re-register a command's own handler with its own schema to observe it,
  to hold it until the test releases it (the handler then runs and answers),
  or to drop the connection; it never answers for it.
  `component_core_client` also registers the `ha_mcp_tools/*` commands. Data
  handed straight to a pure helper follows the same rule: get it from Core.
- What may be replaced: this repository's own collaborators that do not speak
  for Home Assistant (the in-process server, an upstream), an integration of a
  made-up domain through Core's `mock_integration` (see
  `scripts/integration_stand_ins.py` below), and one function or constant on a
  real Core module when the test needs an answer Core cannot be made to give in a
  unit test (a failure, a URL, another Core version's shape). Another Core
  version's shape is for the occasional case that needs it, such as a beta
  change with a fallback to current stable or an update path; it is not a
  per-PR check for older releases. Raise Core's
  real exceptions. A client method is replaced for one thing only: the client
  getting no answer at all (a dropped connection, a timeout), as
  `AsyncMock(side_effect=HomeAssistantConnectionError(...))`. An error reply
  (a 404, a rejected command) is an answer, and comes from Core. To prove a
  call was made, counted or not made, spy on the real method
  (`AsyncMock(wraps=client.get_states)`): it calls through, so the reply is
  still Core's.
- An integration a test runs gets its requirements in the dev group at the
  pins of Core's manifest (`src/unit/ci/test_sync_dev_integration_pins.py` keeps
  them equal). Add its domain to `INTEGRATIONS` in
  `scripts/sync_dev_integration_pins.py`, run that script, then `uv lock`. The
  script writes the pins and their Dependabot ignore entries, and Renovate
  reruns it on every Core bump.
- The frontend is the installed `home-assistant-frontend` (pinned through
  `INTEGRATIONS` like any requirement): a test reads what `hass_frontend.where()`
  names and never writes a frontend build of its own.
- A unit test has no Supervisor: `src/unit/_tools_addons_core.py` serves its
  REST API over real HTTP behind Core's `hassio` integration, which
  `src/unit/_hassio_core.py`'s `set_up_hassio` sets up. What it answers
  is built from Supervisor's own client models (`aiohasupervisor.models`, as
  `app_info()` does) with only the fields the test is about changed, never a
  dict typed into the test. A body the models cannot express is one Supervisor
  never sends.

The ast-grep rules in `rules/` that scan `tests/src/unit/**` and
`tests/addon/**` refuse these in the source. Each rule's `message` says what to
use instead; the rule file shows what it matches and leaves alone:

- `no-hand-made-hass`: a hand-made `hass`; use the plugin's `hass` fixture.
- `no-fake-core-objects`: a fake Core object class; build the real one.
- `no-core-module-stand-ins`: a stand-in module in `sys.modules`; patch one
  function on the real module.
- `no-hand-made-core-replies`: a replaced client method, client or HTTP
  transport, or a hand-written client; take `core_client`.
- `no-shared-fake-clients`: an import from another test module or the
  `mock_client` fixture; take `core_client`.
- `no-stand-in-suppressions`: a comment that switches a check off.
- `no-untyped-core-fixtures`: a Core fixture with no type or `Any`; annotate
  its real type.
- `no-test-websocket-replies`: a WebSocket command or reply the test writes;
  set up the integration that owns it.
- `no-test-registry-store-writes`: a write into a registry's store; go through
  Core.
- `no-typed-in-server-answers`: a server function replaced with a typed-in
  answer; set up what answers it.
- `no-typed-core-objects`, `no-typed-core-frames`: a dict shaped like a Core
  state, registry row, config entry or WebSocket frame; get it from Core.
- `no-typed-core-codes`: a Core error code, translation key or translation
  domain typed into the code that maps or expects one (`core_error_code`,
  `ha_error_code_field`, `expected_error_codes=`, a
  `HomeAssistantCommandError` the test builds, a reply dict handed to
  `ws_failure_code` or `raise_core_refusal`); pass what Core answered in the
  test, or Core's constant where one is expected.

`tests/core_stand_in_guard.py` also checks `sys.modules` after every test body
and fails a test whose stand-in module is still there, which covers
`monkeypatch` swaps and computed names. It cannot see a swap the test has
already undone; `rules/no-core-module-stand-ins.yml` refuses those.

Every grandfather list is empty: the ast-grep rules, `sys.modules` guard,
`SLF001` configurations and mypy check apply to every test outside the
frozen `src/manual_stdio/`. Violations fail Fast Checks.
`src/unit/test_core_reply_rules.py` also keeps the empty
private-access lists exact, so adding an unnecessary exemption fails too. The
lists and the ratchet below stay so that no file can be put back on one.

A new test is never listed. Fast Checks compares every list with the pull
request's base (`scripts/stand_in_lists_ratchet.py`) and fails when a file that
is not in the base appears on one, whatever else the pull request changes. A
file that is in the base may be added only by the pull request that creates the
check or changes what its ast-grep rule matches, because a wider rule matches
older files. The script also fails a rule that is removed (unless the script
names it as retired and its list is empty), renamed or made to scan fewer
files.

A file on a list would be exempt for what it already holds, and an edit to it
could add a faked test, so a listed file a pull request changes is converted:
the same script fails when it is still on any list.

`scripts/integration_stand_ins.py` (in Fast Checks and the commit hook)
refuses `mock_component`, `MockModule` (what `mock_integration` registers),
`mock_platform`, `mock_config_flow` and `hass.config.components.add` under
the name of an integration of the installed Core, also when the name reaches
them through helpers' parameters: the test would run against a stand-in while
the integration's own code never runs (#3178). Set the real integration up,
or register the stand-in under a made-up domain, as Core's own tests do. A
name the check cannot read fails too (one only known at runtime, or given to
a helper handed on instead of called): write it in the call or a constant. A
case is fixed, not listed: only one the real integration was tried for and
cannot serve is recorded, with its reason, in
`src/unit/integration_stand_in_allowlist.yml`, and an entry that matches
nothing fails. The list ratchet treats that file like the lists above, except
that editing a listed file does not take it off, and a file converted off the
other lists may stay on it: it never lists a new file, adds an older file or
integration only when the check's code changed, and takes a file it drops off
every list.

Production code has no public name that only the tests use
(`scripts/test_only_public_names.py`, in Fast Checks and the commit hook): a
helper made public for a test lets it skip the entry point a user reaches.
Call the tool, the command or the script's `main`, and make the name private
or delete it. The script names the few that reset module state between tests.

Private access and typing checks also cover both complete trees:

- Ruff's `SLF001` (`src/unit/ruff.toml`, `addon/ruff.toml`) refuses private
  member access. Setting a private attribute on a Core object forces a state
  Core never produces, and calling a private function skips the entry point a
  user reaches: go through the public command or tool. Importing the name
  (`from module import _name`, or any name from a private module such as
  `ha_mcp._internal`) skips the entry point the same way and SLF001 does not
  see it, so `src/unit/test_core_reply_rules.py` also refuses those imports.
  The vendored packages' import path (`ha_mcp._vendor`) and
  the test trees' own helper modules are exempt; a private name inside a
  vendored package is not.
- `scripts/private_test_access.py` (in Fast Checks and the commit hook)
  refuses a private name passed as a string: to
  `getattr`/`setattr`/`hasattr`/`delattr`, a `patch` or `monkeypatch` target,
  `import_module`, or a `vars(x)`/`x.__dict__` key. It follows constants,
  concatenation, f-strings, loops, `parametrize` values and the arguments a
  local helper receives; a name only known at runtime is left to review. It
  has no list.
- mypy checks both trees against Core's real types
  (`uv run mypy tests/src/unit/ tests/addon/`). A `None` or a placeholder
  assigned where Core declares a type is an error wherever mypy knows the
  object's type: an object the test builds, or a fixture the test annotates.
  An unannotated fixture parameter is `Any` and mypy checks nothing done to
  it, so a test annotates the Core fixtures it takes with their real types
  (`hass: HomeAssistant`, `core_client: HomeAssistantClient`); this is the one
  exception to tests needing no type hints. No module is exempt:
  `pyproject.toml` has no `ignore_errors` list for `tests.`, and the ratchet
  fails a pull request that adds one or checks the tests less in any other
  way: a looser setting, an excluded test path, Core's or our own imports
  skipped, a `mypy.ini` (mypy reads it instead of `pyproject.toml`), or Fast
  Checks no longer running the command above. `no-stand-in-suppressions`
  refuses the switches inside a file: any `# mypy:` setting comment and
  `no_type_check`.

The plugin enforces, for every test:

- a fresh event loop (the E2E tree keeps one session loop, see
  `src/e2e/_conftest_collection.py`);
- no sockets: a test that runs its own loopback listener requests
  `socket_enabled`, and only `127.0.0.1` accepts connections;
- no thread, task or timer left behind (`_no_threads_left_by_the_test` in
  `src/unit/conftest.py` stops the per-process ones).

It also turns on asyncio debug mode for every test. `src/unit/conftest.py`
replaces that fixture: debug mode costs a stat of each frame's source file for
every scheduled callback, so it stays off unless a module is marked
`loop_debug`. Mark a module whose code runs a second event loop or calls into
one from another thread; debug mode then raises on a loop call made from the
wrong thread.

`tests/executor_job_guard.py` also fails a test that leaves a job running in
Core's executor. When `hass` stops, Core interrupts such a job with
`SystemExit`, which can surface in a later test's teardown. Wait for the job,
or replace what starts it, such as the server bring-up a server entry starts
when the integration is set up (`replace_server` in `src/unit/_server_entry.py`).

`tests/logger_registry_snapshot.py` lets a background thread name its first
logger while pytest 9.2.0 walks the logger registry, which otherwise fails the
test with "dictionary changed size during iteration". Remove it with the pytest
release that walks a snapshot.

`tests/stale_bundle_guard.py` fails a test that uses the component's built
bundle while it is missing or was built from another `src/ha_mcp` or
`wheels.json`: the test would run the earlier build's code. A test uses it
when it loads the bundled server, opens a built file by any path (a copy or
a symlink), or starts a process whose command names the component's package.
The failure names the command that rebuilds it.

`tests/sys_path_dedupe.py` removes repeated `sys.path` entries after
collection. A test module that inserts a folder at the front of `sys.path`
makes pytest put the repository root back in front for the next module, and
every copy of the root adds the repository's `custom_components` to that
namespace package's path again. Core lists that folder and reads its manifests
once per entry in every test that sets up `hass`.

### No-component routes under the component

A function that serves only installations without the component carries
`no_component_only` (`src/ha_mcp/tools/no_component.py`). Every unit test
fails when such a function runs while Home Assistant serves the component;
a test that needs a no-component route uses the client without the
component. The one exception is the `legacy_component_fallback` marker,
which turns that setting on for the test: with it an outdated or failing
component takes the no-component route, as the setting does for a user. Do
not add a test of a fallback for a failing bridge outside that marker, and do
not use the marker to make a test of the component path pass. A test whose
subject is the record itself (the guard's own test, or an absence the server
remembers for a window after the component appears) asserts on
`no_component_paths` and clears it.

### No component advice in the embedded server

The embedded server ships inside the component, so a tool error built there
that tells the user to install or update the component fails the test
(`embedded_advice_guard` in `src/unit/conftest.py`): such an error says to
report the failure (`failed_component_remedies`). A test whose subject is the
guard itself reads `embedded_component_advice` and clears it.

## What an E2E Test Is

An E2E test lives under `tests/src/e2e/`. It drives the server as a user's
client would, normally through an MCP client, against a real Home Assistant
(a container or a HAOS VM) that the harness boots. Its world is the test
process and what the harness starts: those machines, emulators and local
servers. Nothing else answers, except Supervisor's real app store in the
tests rule 6 names. It checks what only the whole system shows: wiring,
packaging, transports, each backend's behaviour, and how real Home Assistant
answers. A unit test on real Core is not E2E.

An action that works only when Home Assistant calls an outside service (a
Marketplace install calls GitHub) has no E2E test. A unit test on real Core
covers it, with the service's HTTP replies given by `aioclient_mock`. The
tool's E2E coverage is its other actions; a tool with no other action needs
no E2E test.

## Test Design Rules

Every test under `tests/` follows these. Reviewers check new and changed
tests against them.

1. **Test our code, not the platform.** Assert on behaviour this repository
   owns, not that Python, FastMCP, pydantic or Home Assistant do what their
   docs say. A dependency may set up the failure; the assertion is on how
   our code handles it. See the FastMCP schema-validation note under
   [E2E Test Patterns](#e2e-test-patterns).
2. **Prove the test catches the bug.** Write the regression test first
   and watch it fail, as the root `AGENTS.md` requires. When a test is
   added to a fix that already exists (for example during review), revert
   the fix, confirm the test fails, then restore it. A test that builds its
   input by hand, or covers only a pure helper, can pass with the fix
   reverted.
3. **One property, one test.** Test each property at the lowest layer that
   can see it: logic in unit tests; wiring, packaging and real Home
   Assistant behaviour in E2E. Two tests that assert the same property are
   one too many, whatever layer or client they use. Check for an existing
   test first. In a parametrized table, keep one case per branch, plus any
   value that failed in the wild. If deleting a case leaves coverage
   unchanged, it was a duplicate.
4. **Do not restate the implementation.** Assert the property that must
   hold, not the code's own formula or literals. For example, assert that a
   truncated response is under its size limit, not that its length equals
   the number the code computed. This covers configuration too: a test that
   asserts a value chosen freely (a path, a timeout, a version number) fails
   on a change only because it restates the value, so the revert check in
   rule 2 proves nothing for it. Explain such a value in a comment, or test
   a property that holds across the file, such as every analysis output
   being gated. When something outside the file requires the value, such as
   a ruleset's required check name or a policy that a suite must run,
   assert that requirement.
5. **Make the untestable path testable.** A failure path a test cannot
   reach gets a small, obvious seam the test can replace.
6. **A test supplies its own world.** No reads from the real home directory
   or `~/.ha-mcp`, no network beyond the test's own containers, no answer
   taken from the wall clock, the local timezone or another test's
   leftovers. A call that Core, Supervisor or another container makes to a
   host outside the harness breaks this rule, like a call from the test
   itself. The one exception is a test whose subject is Supervisor's real
   app store (`haos_only/test_canary_addons.py`,
   `haos_only/test_manage_addon_modes.py`). Another test's leftovers
   include the registry entry of a deleted zone or name-keyed storage
   helper (`input_*`, `counter`,
   `timer`, `schedule`, `person`): Home Assistant keeps it for 30 days and
   restores its entity_id (if still free), name, icon, area, labels and
   disabled state when an item with the same storage id is created, and
   that id is the slugified name. A test or fixture that creates one gives
   the name a fresh suffix, such as `uuid.uuid4().hex[:8]`. Code that reads
   the clock takes `now` as a parameter, unless the test harness already
   controls the clock (the JSDOM harness below does).
   See **Config-dir isolation** below.
   Installing a pinned dependency or pulling a pinned image, in job setup
   or when a fixture starts a container, is not test network access. Do
   not commit third-party or generated files to satisfy this rule.
7. **Name the defect.** The test name, and its docstring or the
   framework's own description, say what breaks for the user, not the
   function name.

## Test Patterns

- Tests expecting tool **success**: use `mcp.call_tool_success()` inside `MCPAssertions` context
- Tests expecting tool **failure**: use `mcp.call_tool_failure()` inside `MCPAssertions`
  context. It rejects any result `assert_mcp_success()` would accept — including the
  tools that succeed with no `success` key (such as `pending_restart`)
  — so it genuinely proves the call failed. Prefer also passing `expected_error` to pin
  *which* failure; about half the current call sites omit it and assert on the returned
  dict themselves instead, which is equally fine.
- `safe_call_tool()` is for calls whose outcome the test does **not** assert: removing
  or aborting, in a `finally` block, something the test created or opened, and
  service-availability probes. It swallows `ToolError` and returns a parsed dict, so using
  it for an expected failure means nothing verifies the call failed at all.
- A `finally` block that puts back state a later test on the worker reads runs its steps
  in `CleanupSteps` (`src/e2e/utilities/cleanup.py`): one `with cleanup.step():` per
  step. A tool call in a step goes through `MCPAssertions(client).call_tool_success()`;
  a helper counts as checked when it raises on failure. Removing or aborting, in the same
  block, something the test created or opened may stay on `safe_call_tool()`, in a step
  of its own. A step that raises an `Exception` or calls `pytest.fail()` or
  `pytest.skip()` is logged, and the next step runs. A failed step fails a test whose
  body passed or was skipped; after a failed body it is only logged, so pytest reports
  the body's own failure. Enter `CleanupSteps` as the first statement of the `finally`
  block, and not in a `try`/`finally` that runs while another exception is handled (an
  `except` in the `finally` block, a caller's `except`) or whose body raises an exception
  the caller expects (`pytest.raises`): it would read that exception as a failed body and
  only log a failed step. A restore that must never fail the test keeps its own
  `try`/`except` and a comment saying why.

## E2E Test Patterns

**FastMCP validates required params at schema level.** Don't test for missing required params:
```python
# BAD: Fails at schema validation
await mcp.call_tool("ha_config_get_script", {})

# GOOD: Test with valid params but invalid data
await mcp.call_tool("ha_config_get_script", {"script_id": "nonexistent"})
```

**Automation configs come back as Core stores them:** the automation tools send the config to Core as written and `ha_config_get_automation` returns Core's stored body verbatim, so `python_transform` operates on that body. Core itself renames the singular root keys `trigger`/`condition`/`action` to the plural forms and `service` to `action` while validating a write (Core's backward-compat validators: `cv.renamed` for the root keys, the service schema's own rename for `service`; both rename in place and the config view stores that dict), and refuses a config holding both forms of one key; a trigger's `platform` key is kept. So a config written with singular keys reads back plural, and `test_data_factory.automation_config`'s singular `trigger`/`action` defaults must be overridden with the same singular keys, never the plural ones.
An automation or script Core has loaded but its config API answers "Resource not found" for (defined in YAML or a package) is read from Core's loaded definition on get (`source.kind` is `yaml`) and is CONFIG_NOT_FOUND on set and remove. The component's lookup reports `loaded`; while Core has not loaded the automation, `references` holds at most the blueprint it names and the get tool warns. The reference validator reads Core's verdict from the component's `config_references`; without the component it reports `validation.references_unchecked`.

**Poll after creating entities.** After creating an entity (automation, script, helper, etc.), HA needs time to register it. Never search/query immediately — use polling helpers from `tests/src/e2e/utilities/wait_helpers.py`:
```python
from ..utilities.wait_helpers import wait_for_tool_result

data = await wait_for_tool_result(
    mcp_client,
    tool_name="ha_search",
    arguments={"query": "my_sensor", "search_types": ["automation"], "limit": 10},
    predicate=lambda d: len(d.get("automations", [])) > 0,
    description="ha_search finds new automation",
)
```
Other available helpers: `wait_for_entity_state()`, `wait_for_condition()`, `wait_for_state_change()`. See `wait_helpers.py` for the full set.

**Exception handling in polling helpers.** `wait_helpers.py` catches a narrow `_POLLING_TRANSIENT_ERRORS` tuple inside retry loops; bugs like `TypeError` / `AttributeError` / `KeyError` / `AssertionError` propagate immediately. Don't broaden to `except Exception`.

**Z-Wave without a radio.** `start_zwave_mock()` (`src/e2e/utilities/zwave_mock.py`) runs the dev environment's Z-Wave emulator (`.github/dev-ha-env/emulators/zwave_mock/server.mjs`) on the packages pinned in `tests/zwave_mock`, in a Node container: a Z-Wave JS server whose driver talks to zwave-js's mock controller in the same process, with one switch node; 2 s after an inclusion starts an S2 device joins (it logs its DSK and PIN at startup), and an exclusion removes the device that joined last. The `zwave_network` fixture in `src/e2e/tools/test_radio_management.py` adds Core's `zwave_js` entry for it and removes the entry after the class, so every other test still runs without a radio. Tests that use it are `container_only`: the Home Assistant container reaches the server over Docker's bridge. A test that starts inclusion or exclusion stops it in its `finally`. The mock has no firmware update service and does not finish a hard reset. To move the pinned versions, edit `tests/zwave_mock/package.json` and run `npm install --package-lock-only` in that directory.

**Matter without a radio.** `start_matter_rig()` (`src/e2e/utilities/matter_device.py`) runs the dev environment's `.github/dev-ha-env/emulators/matter_device`, a matter.js on/off light commissionable over IP, and the Matter Server image (`MATTER_SERVER_IMAGE` in `tests/test_constants.py`) with the test-net DCL enabled, so the server trusts the light's test certificates. Matter needs mDNS and IPv6, which Docker's default bridge does not carry, so both containers use host networking (Linux only); the Home Assistant container reaches the server through the bridge gateway. Tests that use it are `container_only`.

## JS Behaviour Testing (`tests/js/`, `tests/src/unit/_js_harness.py`)

Every rendered `<script>` body in the repo (`src/ha_mcp/settings_ui/` — page
HTML in `settings.html`, client JS in `settings_js/`;
`src/ha_mcp/auth/consent_form.py`; every `.astro` page under `site/src/`)
gets parse coverage automatically via
`tests/src/unit/test_rendered_scripts_parse.py`. The discovery walker in
`_js_harness.py::discover_script_surfaces` picks up new surfaces on its
next run — no registration needed when you add a new UI.

For behavioural tests, use the JSDOM harness:

```python
from ._js_harness import extract_script_body, run_script

script = extract_script_body(rendered_html)
result = run_script(
    script,
    initial_html="<!DOCTYPE html>...",
    fetch_map={"/api/foo": {"status": 200, "json": {...}}},
    broadcast_events=[{"channel": "ch-name", "data": {"type": "..."}}],
    invoke="await window.someExposedFn();",
)
assert result.reloads == 1
assert result.broadcasts_of_type("restart-required")
```

The harness fakes `setTimeout` / `setInterval` / `Date.now` on a virtual clock, stubs `fetch` from a URL map, captures `location.reload` via JSDOM's `jsdomError` channel, and provides a `BroadcastChannel` shim. `new Date()` / `performance.now()` continue to report wall time — only the three sources above are faked.

Each pytest worker sends all its runs to one long-lived node process, and every run gets a fresh JSDOM window. A run that times out, crashes node or garbles its reply ends that process; the next run starts a new one. `tests/src/unit/test_js_harness_worker.py` covers this.

Astro `<script>` blocks without `define:vars` / `is:inline` are TypeScript by default — pass `language="ts"` to `run_script`. A page whose `<script>` imports modules (the setup wizard) is bundled first with `bundle_inline_script`, which resolves the imports from the page's directory and returns plain JS; `module_exports` reads a module's exported data (the wizard's `data.ts`) so tests use production data instead of a copy.

CI installs Node + jsdom in the `unit-tests` job. Local devs without `tests/js/node_modules/` get clean skips. Each harness run has a 15s node timeout; set `HA_MCP_JS_HARNESS_TIMEOUT=<seconds>` to raise it on slower hardware.

JSDOM computes no layout. A test about widths or overflow drives Chromium through Playwright, as `TestNarrowLayout` in `tests/src/unit/test_settings_ui_page.py` does. CI installs the browser in both unit test jobs and fails without it; locally the tests skip with the install command.

**Transient UI + the fake clock:** timed UI (e.g. the save toast, ~4s auto-dismiss) is gone from `result.dom` by capture time because the virtual clock fast-forwards. Stamp state into a `data-` attribute *inside* `invoke` to read it live. Avoid substring false-positives too — `"ha-toast" in result.dom` matches the always-present `#ha-toast-region`; assert the specific variant class.

**Config-dir isolation:** `tests/src/unit/conftest.py` gives every unit test its own empty `HA_MCP_CONFIG_DIR` and sets `HA_MCP_DISABLE_SETTINGS_UI`, so no unit test reads or writes `~/.ha-mcp` or starts a settings sidecar. A sidecar or startup test that needs the sidecar unsets `HA_MCP_DISABLE_SETTINGS_UI` with `monkeypatch`; a test of the default data-dir resolution unsets `HA_MCP_CONFIG_DIR` and fakes `Path.home`. Core writes into its own config directory too (it copies its blueprints there when `automation`, `script` or `template` is set up), so `hass_config_dir` in `tests/src/unit/conftest.py` and `tests/addon/conftest.py` gives every unit and app test a temporary one; a file overrides it only to prepare that directory, and CI fails when Core's shared `tests/testing_config` appears. In E2E, `src/e2e/_collection_data_dir.py` does the same for collection, and the `in_process_data_dir` session fixture points the in-process server's `HA_MCP_CONFIG_DIR` and `HAMCP_BACKUP_DIR` at a temporary directory.

**Git isolation:** `_unit_test_env` in `tests/src/unit/conftest.py` also removes every inherited `GIT_*` variable and sets `GIT_CONFIG_GLOBAL=os.devnull` and `GIT_CONFIG_NOSYSTEM=1`. lefthook runs the unit suite inside a git hook, and the hook's variables point at the contributor's repository: `GIT_DIR` and `GIT_INDEX_FILE` in a linked worktree, an absolute `GIT_INDEX_FILE` for `git commit -a` or `git commit <paths>` in any checkout, and `GIT_CONFIG_PARAMETERS` for `git -c`. The fixture strips the whole prefix because a list of names misses some of them. The contributor's global config (commit signing, identity) must not reach the tests either. Git that runs before that fixture, from a fixture scoped wider than function or at import time, passes an `env=` without any `GIT_*` from `os.environ`, plus those two variables: the module-scoped `changelog` fixture in `test_changelog_template.py` takes only `PATH` from `os.environ`.

When adding a new UI surface:
- Python-rendered HTML: register the renderer in `_js_harness.py::_PY_RENDERERS`.
- Astro page: drop the `.astro` file under `site/src/`; discovery walks automatically.
- Behavioural tests: add a `test_<surface>[_<subject>]_js_behavior.py` module beside the existing `tests/src/unit/*_js_behavior.py` files. A large surface splits by subject, as the settings UI does.
