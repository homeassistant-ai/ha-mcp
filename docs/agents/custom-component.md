# Custom component development

Read this document before changing `custom_components/ha_mcp_tools/` or a
server feature that depends on the component. The component (installed through
the Marketplace) contains the embedded server; external servers install separately; see
[Compatibility](#compatibility) for which version skew matters.

## Version cycle

The Marketplace component contains the server and shares its release version.
Semantic-release stamps the manifest, `COMPONENT_VERSION` and the server's
`MIN_COMPONENT_VERSION` from `pyproject.toml` before building the release ZIP.
The Component Version Gate checks the manifest and component versions. Never
edit the stamped versions by hand. Git ignores the dependency wheels,
`server.whl` and `private-imports.zip`: CI builds them for tests, and a
release ships them in the `ha_mcp_tools.zip` that `hacs.json` names, which is
what the Marketplace installs.

The stable release and the distribution mirror's release carry the same ZIP.
Publish Dev Channel stamps the plain next-release component version and the
server's development version on the tag's commit and attaches the ZIP built
from that stamp. The mirror publishes the same snapshot and ZIP as a
pre-release. Existing server clients parse the component
version as integers, so only the server build version carries the dev suffix.

`MIN_COMPONENT_VERSION` is the component version every call to the File & YAML
Tools entry's services needs: the release's own. That covers the file and YAML
tools, their backups and the settings UI's
file handlers. An external server (app (add-on), Docker, pip) refuses them on a
component older than itself and says to update it, so every stable release
asks its users for the matching component.

Between releases the number cannot tell builds apart: an unreleased build
(master, E2E, the dev environment) reports the last release's number while
already carrying new code, and every development pre-release cut while a
release is pending reports the same plain number. A change that needs a
service or argument added since the last release therefore gates on its own
signal, as `ha_write_file(edits=...)` does by finding `edit_file` in the
service registry (`_assert_file_edits_supported`). Only an external server is
affected; the in-process server runs the build shipped inside the component.
This gap is accepted: pre-release users update the component from the
Marketplace.

## Compatibility

The embedded server always runs the build shipped inside the component. An
external server (app, Docker, standalone) updates on its own, and in practice
before the component, so the skew that matters is a newer server meeting an
older component. The capability handshake detects it.

Running an outdated component is not supported, on any install. When a
component answers but does not advertise a capability a tool needs, the tool
fails and tells the user to update the component. The server requires every
capability the component of its own release advertises
(`REQUIRED_CAPABILITIES`, held equal to the component's list by a unit test),
so a component missing any of them is outdated for every call. Do not rebuild
the missing behaviour on the server side, and do not keep a second capability
or code path for an older component.

A component that is installed and fails a command (an error reply, a refusal,
a malformed result or a timeout) is an error the tool reports with the
component's own code and text, on every install. It is not a reason to take
the route for installations without the component: a bridge that fails gets
fixed. The handshake follows the same rule: an `info` that Home Assistant
answers with an error or a malformed reply is an installed component that
fails, and only `unknown_command` with no enabled config entry of the
component, or a Home Assistant that was not reached, means no component is
installed.

A step after a write Core already saved (a post-write lookup, the recorder
wait) reports the component's failure as a warning: a retry would repeat the
write. A step that only explains another error may fail with the component's
own error.

A case that needs the component to fail, the connection to drop mid-call, or
Core's own API to fail is not a defect when the answer says to install,
update or repair the component, or in the embedded server to report it. A
write Core applied but reported as failed is one.

There is no fallback. When a component is installed, every component-backed
route goes through it, and an outdated or failing component is that call's
error, never a reason to take another route. That includes a component Home
Assistant holds an enabled config entry for whose commands do not answer: it
is installed, and the call fails. On an external server the error's first
suggestion is to try again if Home Assistant started less than 30 seconds
ago: Core answers before it has set the component up. The embedded server
ships inside the component, so its errors and warnings never tell the user to
install or update it; a failed command there says to report the issue. The
route for installations without the component runs only when no component is
installed (no enabled config entry and no answer to the handshake), and only
on an app, Docker or standalone server. The embedded server is the
component, so it never takes that route (see the
[native contracts](native-core-contracts.md#choose-the-authoritative-path)).

The `legacy_component_fallback` setting (off by default; the embedded server
does not offer it and ignores it) is one exception: with it on, an external server that
meets an outdated or failing component takes the no-component route with its
notice instead of returning the error. It exists for a user who cannot update
the component yet. It re-enables routes that already exist and is no reason
to write, extend or repair one: the no-component routes are frozen, and the
answer to a gap in them is to install or update the component.

`ha_report_issue` is the other exception: an outdated or failing component is
what the user reports with it. It answers in any state of the component, says
first in `warnings` what is wrong with it and, outside the embedded server,
how to fix it, and fills a section the component does not serve from what
Core serves, or says why it is missing. With `legacy_component_fallback` on, a
log command the component refuses is named only there or in the notice above
the log Core then serves.

What a write does when its bridge command may have run is that tool's own
rule, because such a write cannot simply be repeated; the
[native contracts](native-core-contracts.md#choose-the-authoritative-path)
describe `ha_call_event` and the todo bridge.

A component newer than the external server that calls it is unlikely and does
not shape a design. Do not keep a server-side fallback, a second code path or a
frozen schema for it. An old command may stay registered while it costs
nothing; remove it once it gets in the way.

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
in the release ZIP; a branch is loaded on a dev environment from a snapshot
branch ([dev environment guide](../dev-ha-env.md)). Native wheels target CPython 3.14 on musl x86-64 and ARM64.
The scheduled compatibility workflow boots the released and master components
on both the stable and beta images and checks every preinstalled distribution
against its version before Core loaded the integration.

The dashboard card checks run on two npm builds the bundle carries too
(`page_scripts`): core-js (`core-js-bundle`), for the browser APIs QuickJS
lacks such as `URL`, and linkedom, the DOM. `bundle/core-js.json` and
`bundle/linkedom.json` pin each one's version and the registry's integrity
hash. Whenever the script fetches the wheels, it also downloads those
releases, checks each against its hash and writes `bundle/core-js.js` and
`bundle/linkedom.js`, which git ignores and the release ZIP ships. The
component only reads those files and never downloads them; without them (a
checkout whose bundle was not built), card checks are unavailable and say so.
A version bump changes only the pinned version: the script without `--check`
takes that release's integrity from the registry, and with `--check` it fails
a pin whose integrity is not its version's.

The `hacs.json` minimum is the oldest Core that HA-MCP installs and runs on, not
a supported or tested version. Support follows the
[repository's Home Assistant version policy](../../AGENTS.md#testing-and-verification):
current stable, plus the active beta where a fallback keeps stable working.
Releases between the minimum and current stable may lack features or behave
differently; a user who keeps an older Home Assistant can install an older
HA-MCP release. Do not add
fallbacks or tests for them; an older release is tested only to verify an
update path.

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
those services on Home Assistant's live service registry—not the capability
list.

When changing component-backed behavior:

- Update the component producer, server consumer and capability gate in the
  same pull request. A new component-backed feature gets no fallback, and an
  existing no-component route gets no new behaviour: the
  [native contracts](native-core-contracts.md#choose-the-authoritative-path)
  freeze those routes.
- Serve shared commands identically from both entry types.
- Gate privileged or beta behavior on an explicit tools-entry signal.
- Exercise both topologies, including the no-tools lanes described in
  [`tests/AGENTS.md`](../../tests/AGENTS.md#no-tools-lanes-e2e_no_tools_entry1-2292).

## Embedded server security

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
