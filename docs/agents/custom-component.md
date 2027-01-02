# Custom component development

Read this document before changing `custom_components/ha_mcp_tools/` or a
server feature that depends on the component. The component (installed through
the Marketplace) contains the embedded server; external servers install separately; see
[Compatibility](#compatibility) for version mismatches.

## Version cycle

The Marketplace component contains the server and shares its release version.
Semantic-release stamps the manifest and `COMPONENT_VERSION` from
`pyproject.toml` before building the release ZIP.
The Component Version Gate checks the manifest and component versions. Never
edit the stamped versions by hand. Git ignores the dependency wheels,
`server.whl` and `private-imports.zip`: CI builds them for tests, and a
release ships them in the `ha_mcp_tools.zip` that `hacs.json` names, which is
what the Marketplace installs.

The stable release and the distribution mirror's release carry the same ZIP.
Publish Dev Channel stamps the server and component with the same version,
`<next release>.dev<commit count>`. The mirror publishes the matching
snapshot and ZIP as a pre-release. The manifest, the `ha_mcp_tools/info`
handshake and the File & YAML Tools bootstrap all report the full version.

The server compares the component's version with its own; see
[Compatibility](#compatibility). An unstamped branch, E2E build or dev
environment reports the last release's number for both server and component;
the HAOS test harness builds its dev app's server with the component's
version, and Supervisor's app version still carries the commit.

## Compatibility

Server and component release in lockstep at one version. The embedded server is
the build inside the component; an app (add-on), Docker or standalone server is
updated with it. A different version on either side is not supported, and no
code or test keeps one working: no automatic fallback, second code path, frozen
schema, or request key or argument only the other version sends. The server
compares the component's version with its own, and any difference is the
**Outdated** error below.

Use the same discovery and error handling for the app, Docker, standalone
and embedded servers. Ask Home Assistant for `ha_mcp_tools/info` on the
caller's WebSocket. Keep its answer or a confirmed absence for that user's
connection. Ask again after a reconnect, and check an absent
installation again after 30 seconds: enabling a disabled entry sets the
component up without a restart. The component shares Home Assistant's URL,
token and connection. A lost connection tells us nothing about installation.
A rejected token stops the request.

- **Absent.** Only `unknown_command` for `info` with no enabled config entry
  establishes absence. An external server then takes the tool's existing
  no-component route and, where that route returns less, tells the user to
  install the component and add its File & YAML Tools entry, or to enable
  that entry: Core sets up no integration whose entries are all disabled, so
  after a restart an installed component whose entries are all disabled looks
  the same. The embedded server never takes that route (see the
  [native contracts](native-core-contracts.md#choose-the-authoritative-path)).
- **Starting.** Core can answer before it registers the commands of an
  enabled entry. Tell the user to try again within 60 seconds if Home
  Assistant recently restarted. Include that note in a degraded read's
  warning too. Probe again on the next call and keep the no-component route
  closed throughout startup. A failed reconnect still cannot establish
  absence. Keep registry settings already read, but omit exposure data
  until Core registers the commands.
- **Setup failed.** If all enabled entries have a setup or migration
  error, point to Home Assistant's Repairs and setup log. Do the same when
  Core's `state` is `RUNNING` and every enabled entry is still `not_loaded`:
  the integration failed before Core reached its entries (an import or a
  dependency). Core can still retry an entry in `setup_retry`, so keep the
  startup advice for it.
- **Not loaded.** In safe or recovery mode Core loads no custom
  integration; say so and point to a normal restart instead of a retry.
- **Outdated.** The component's version differs from the server's; in
  practice the component is older, because an external server updates first.
  Every call that needs the component fails with an error that says to update
  it. Do not rebuild the missing behaviour on the server. The embedded server
  ships with its component, so the two cannot mismatch: a failure there is
  reported, never answered with update advice.
- **Current.** Preserve Home Assistant's error code and message. Report a
  malformed reply as an internal error with `ha_report_issue`. If Core
  no longer knows a command it served, discard the cached handshake for
  the next call. A route that skips a command has no evidence of a
  failure. Never suggest installing, updating or repairing a current
  component in either deployment.

A step after a write Core already saved (a post-write lookup, optional
time zone metadata or a recorder wait) reports its error as a warning.
A retry would repeat the write. A step that only explains another error
may fail with its own error.

A case that needs the component to fail, the connection to drop mid-call, or
Core's own API to fail is not a defect when the answer reports that failure.
A write Core applied but reported as failed is.

The `legacy_component_fallback` setting is off by default. It is an opt-in
that turns on unsupported routes for external server users: an outdated
component or a failed command then takes an existing no-component route with
its notice. The embedded server does not
offer the setting and ignores it. Those routes are frozen (see the
[native contracts](native-core-contracts.md#choose-the-authoritative-path)).
A case that arises only with the setting on, on any route, gets no fix, test
or review finding.

`ha_report_issue` works in any state. Its first warning describes the
problem, and each section includes what Core can supply or says why the
information is missing. With `legacy_component_fallback` on, a refused log
command can appear in the notice above the log Core then serves.

What a write does when its bridge command may have run is that tool's own
rule, because such a write cannot simply be repeated.

For component behavior changes, follow the
[repository live-testing requirement](../../AGENTS.md#testing-and-verification)
before merge, using the user's choice of the
[live dev environment](../dev-ha-env.md) or another live Home Assistant.
The dev environment runs a fork branch's component and server against a
throwaway Home Assistant on a GitHub runner, so live
validation does not require merging or publishing a release first. Start
with the embedded server and File & YAML Tools entry, then exercise the
other affected topologies described below. Follow the environment guide for
setup, iteration, and cleanup when using it; this manually dispatched
environment is separate from automated CI.

## Dependencies shared with Core

The component bundles the server and distributions absent from the official
Home Assistant images. Its manifest has no Python requirements. Libraries
present in the image stay at Core's versions, including when another
integration has already imported them. Keep the server compatible with the
image versions when updating shared dependencies. A dependency Core pins
exactly gets a floor only in `pyproject.toml`: `uv.lock` follows Core's pin,
and Fast Checks fail a ceiling or a pin of our own on it.

Shared packages are Core's own runtime: Core's constraints hold the ones it
pins exactly, and the `uv pip install --upgrade` Core runs for any
integration's unsatisfied requirement can move the others (idna, certifi) on
disk under the modules Core loaded. Those modules keep working; a submodule
Core has not imported yet loads from the new files and can fail to import
until the next restart (idna 3.21 loaded, 3.22 on disk: `import idna.codec`
fails). Neither is a reason to refuse startup, so the server does not audit
them: it fails only on an import that actually fails. During startup, a
server that answers no request for `UNANSWERED_SECONDS` files the restart
repair; nothing probes it once it has answered.

Renovate regenerates the locked dependency wheels and inventory. PR checks
build the server wheel and private-import overlay from the checkout, including
the skills submodule. Neither archive is committed: a checkout holds them only
after `uv run --locked python scripts/bundle_component.py --check --archives build`. Stable and dev
release jobs build and verify them after stamping their versions and ship them
in the release ZIP. The [dev environment](../dev-ha-env.md) builds the
archives on its runner when the embedded server's switch ref moves.
Native wheels target CPython 3.14 on musl x86-64 and ARM64.
The scheduled compatibility workflow boots the released and master components
on both the stable and beta images (master on a newer minimum instead of stable)
and checks every preinstalled distribution against its version before Core
loaded the integration.

The dashboard card checks, and every read that shows a frontend page on the
page host (`page_host`), run on two npm builds the bundle carries too
(`page_scripts`): core-js (`core-js-bundle`), for the browser APIs QuickJS
lacks such as `URL`, and linkedom, the DOM. `bundle/core-js.json` and
`bundle/linkedom.json` pin each one's version and the registry's integrity
hash. Whenever the script fetches the wheels, it also downloads those
releases, checks each against its hash and writes `bundle/core-js.js` and
`bundle/linkedom.js`, which git ignores and the release ZIP ships. The
component only reads those files and never downloads them; without them (a
checkout whose bundle was not built), card checks and those reads are
unavailable and say so.
A version bump changes only the pinned version: the script without `--check`
takes that release's integrity from the registry, and with `--check` it fails
a pin whose integrity is not its version's.

The `hacs.json` minimum is the oldest Core that HA-MCP installs and runs on, not
a supported or tested version: support, fallbacks and tests follow the
[repository's Home Assistant version policy](../../AGENTS.md#testing-and-verification).
A user who keeps an older Home Assistant can install an older HA-MCP release.

### A minimum ahead of the pinned Core

Master, and so the development channel, can need a beta before Core releases it.
Name the beta itself (`2027.1.0b0`): the Marketplace and Supervisor count a beta
as older than its release, so a minimum of `2027.1.0` refuses it. Raise
`hacs.json`, the dev app's `homeassistant:`, `const.py` and `core_floor.py`,
after the scheduled stable release on the 1st. Leave two things alone:

- **The Core pins** are Renovate's. Until its update reaches them, the tested
  Core is the minimum instead of the pin (`core_to_test` in
  `tests/test_constants.py`), in the lanes and in
  [local unit tests and mypy](development.md#test-commands).
- **The stable app's `homeassistant:`**, which Supervisor reads from `master`
  too. The stable release raises it (`_update-addon-config.yml`). Renovate's
  update to the new monthly Core starts that release.

## Two entries, one command surface

The integration has two config-entry types:

- **HA-MCP Server** runs the server in-process and exposes it through a Home
  Assistant webhook.
- **File & YAML Tools** registers privileged filesystem and YAML services.

Both entries register the shared `ha_mcp_tools/*` WebSocket command surface.
An external server therefore reaches in-process capabilities through the tools
entry alone. Every shared handler must read live Home Assistant state rather
than tools-entry `hass.data`, or a server-entry-only installation breaks.

`async_register_command` is idempotent, and Home Assistant provides no
unregister operation. Commands remain registered after an entry unload until
Home Assistant restarts. Do not attempt to tear them down; do clear that
entry's `hass.data` caches so the next setup reads storage again.

Privileged filesystem and YAML services remain tools-entry-only. The
`ha_mcp_tools/info` command answers for either entry, so the server gates
those services on Home Assistant's live service registry, not the
handshake.

Add a `ComponentCommand` to the feature module's `COMMANDS` tuple. Give it
the short name, schema without `type` and async handler. Run blocking work in
the executor. List new modules in `websocket_api.FEATURE_MODULES`. The
registry supplies the prefix, admin gate, and caller context. A command needs
no capability: the server calls any command of a component whose version
equals its own.

When changing component-backed behavior:

- Update the component producer and the server consumer in the same pull
  request. A new component-backed feature gets no fallback; the
  [native contracts](native-core-contracts.md#choose-the-authoritative-path)
  freeze the no-component routes.
- Serve shared commands identically from both entry types.
- Gate privileged or beta behavior on an explicit tools-entry signal.
- Exercise both topologies, including the no-tools lanes described in
  [`tests/AGENTS.md`](../../tests/AGENTS.md#no-tools-lanes-e2e_no_tools_entry1-2292).

## Embedded server security

The server in `embedded_server.py` runs its own thread and event loop.
Keep the WebSocket boundary even in that process. Core runs the handlers
on its loop, checks the token and administrator status and supplies the
caller's context. Direct calls would have to cross loops and reproduce
those checks, including revocation, to preserve the
[security model](../../SECURITY.md). Discovery already uses one successful
probe per user and connection.

The in-process server accepts active human Home Assistant administrators and
makes upstream calls with an administrator's long-lived access token
(`server_credentials.py`): one the user pastes, or one issued at setup from the
login of an account the user chose, which the component revokes on a switch or
removal. The component never creates an account: entries from older releases
keep their provisioned pair while it works,
and a missing or refused credential files the fixable `server_token_needed`
repair instead. The token is passed in memory, not through the Home Assistant
process environment; disabling the entry stops the server, and so does the
entry's **Access** switch (disabled by default) while the entry stays loaded.
Removing the entry deletes only an account an older release created, never the
user's.

The settings panel reverse-proxies the web UI through Home Assistant. Browser
access uses a short-lived HttpOnly session cookie issued to an authenticated
administrator. Every request revalidates that the session still maps to an
active administrator. Never expose the loopback secret path or place a token or
secret in a URL. The administrator's settings export is the one deliberate
exception: a file download that carries the connection secrets, never a URL. A
pending approval token may also appear in a URL, when a notification link names
a card (`/ha-mcp?tab=tool-security-policies&token=…`): it is not a credential —
the policy endpoints still require the administrator session — and the same
token travels in `ha_mcp_approval_requested` and in the
`USER_APPROVAL_REQUIRED` error.

The full threat model and route-ownership rules are in
[`SECURITY.md`](../../SECURITY.md).
