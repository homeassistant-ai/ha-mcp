# Native Home Assistant contracts

Read this before changing tools that wrap Home Assistant APIs, whether they
read or write. Core owns its request schemas, defaults, conversions and
response fields. HA-MCP owns tool orchestration and safety policies.

Native covers Core, the frontend, Supervisor and the hassio proxy alike. Build
a tool on the native path that serves it best; the transport, parameters and
response shape the tool has today are not constraints. When more than one
native path exists (Core REST vs WebSocket, Supervisor vs Core), compare what
each accepts and returns (error text and codes, contexts, fields) and build on
the one that does more, keeping the other only for a capability the first
lacks. Every capability an agent has today stays reachable; how the old tool
reached it does not have to.

Fix a bug in a path that keeps a copy of Core's rules by moving that path to
what Home Assistant serves, not by correcting the copy.

This document holds the rules for building tools, not each tool's contract.
The tool-specific passages already here are worked examples of those rules.
A change does not add a section for its own tool: the tool's contract lives
in its code, its `Field` texts and its tests, and a copy here only duplicates
them. Add a rule here only when other tools need it, written as a general
rule rather than as one tool's behaviour.

## Decide on the code, not the wording

Route an error on its code, HTTP status or exception type, never on its
wording. Core, the Supervisor and the frontend reword messages between
releases, and a branch on the wording then stops firing without failing
anything. Pass the native code and message through to the caller, and add
suggestions on top of them only where the caller could not tell what to do
next from Home Assistant's message alone (in `suggestions` on an error, `hint`
beside a result field, where it starts with `HA-MCP hint:`). A suggestion is
short and gives the next step or a possible cause. It does not repeat what the
result already says, and it never states a cause the code did not read: it
says what may have happened.

Where the sender gives one code to several causes and nothing else tells them
apart, the wording test goes in `error_wording.py` (one in `src/ha_mcp`, one in
the component), under a comment naming the source that sends the text. `scripts/error_wording.py`
fails Fast Checks on a wording test anywhere else and has no list.

## Return what Home Assistant answered

A tool returns Home Assistant's own answer: the result of a read, the item or
result a write returns, the code and message of a refusal. HA-MCP's own fields,
hints and suggestions go beside it and never hide, replace, rename or drop it.
Where a write returns what it stored (`config/entity_registry/update` returns
the `entity_entry`), the tool returns that, not the value it sent: Core may
coerce a value, or store one the tool expected it to refuse. A call Home
Assistant answers with nothing has nothing to pass on.

This does not forbid the limits described elsewhere: query bounds, pagination
and field selection that the result discloses, readable names and local
timestamps, entity visibility, and the opt-in `redact_secrets`.

The `discarded-reply` rule of the native-contract check fails an awaited call
whose answer is thrown away. It goes by names in that one statement
([what it matches](development.md#code-quality)); an answer that is kept and
then left out of the result is for review to catch.

## Choose the authoritative path

The `ha_mcp_tools` component runs inside Core and gives tools such as
`ha_search` direct access to its registries, schemas, collections, flows and
processors. Prefer the component when in-process access adds a capability,
preserves Core behaviour the public API cannot express, or removes a copy of
Core logic. Use Core's REST or WebSocket endpoint directly when it already
provides the same behaviour and a new bridge would only relay the response.

Update the component producer and the server consumer in the same pull
request, on both component entry topologies.

The routes for installations without the component are frozen. They keep
working but get no new behaviour, option or refinement (more fields compared,
more of what it missed named), and no tool gets a new one: a new feature is
built on the component only, and an installation without it gets a hint that
the feature needs the component. Touch a no-component route only to keep it
working when the tool around it changes, or to delete it; it gets no fix, test
or review finding of its own.

A no-component route is code that serves only an installation without the
component (defined below); the opt-in `legacy_component_fallback` also turns
it on, unsupported, for an outdated or failing one. Otherwise an installed component that is
outdated, or that itself fails or does not answer a command, is an error, never
a fallback; the [component guide](custom-component.md#compatibility) says which
advice each case gets, and a refusal Core gives through the component passes on
as Core's error. A read or write every installation sends straight to Core's
REST or WebSocket API, the embedded server included, is not a no-component
route: it may change, reaches installations without the component too, and is
not gated. When a tool gains such a route, delete its no-component route in the
same change.

A path can also be component-only by design when the fallback would be a copy
of Core's rules: the reference check on automation, script and scene writes is
one, since Core's API validates a config's trigger, condition and action lists
and serves the target lookups and registries, but does not collect an unsaved
config's references, and a server-side copy of that part is the hand-kept
walker it replaced. Without the component the write says the references went
unchecked.

"The component" is the `ha_mcp_tools` integration's shared `ha_mcp_tools/*`
command surface, which both of its config-entry types serve: the HA-MCP Server
entry that runs the embedded server, and the File & YAML Tools entry. The
embedded server reaches every bridge through its own Server entry; a bridge
that works only while the File & YAML Tools entry is present is a bug: that
entry exists as the user's opt-in to filesystem and YAML access for the agent,
only the privileged filesystem and YAML services are tools-entry-only, and
nothing else belongs behind it. An installation "without the component" has
neither entry enabled: a standalone, Docker or app server on a Home Assistant
where the integration is not installed, or where its entries were all disabled
when Core started and none has been enabled since (Core then sets up no part
of it).

A change that does not touch the component is held to the same rule. A Core
rule or value copied by hand on the server side is replaced by what Home
Assistant serves: Core's REST or WebSocket API where that serves it, otherwise a
component bridge to the actual Core schema, collection or flow, never a tidier
copy. Do not translate Core's validator into a handwritten one, nor keep one
because the WebSocket API cannot express what Core accepts: that is the case
the component exists for. "It works without the component" does not justify a
copy; that installation gets less, its route says so, and the answer for a user
who wants more is the component.

Component and server release in lockstep at one version, and the component
contains the server build it runs, so a bridge and its consumer ship together.
A server and component of different versions are not supported: the server
compares the two versions and answers any difference with the update error
(see the [component guide](custom-component.md#compatibility)), so a bridge
needs no capability of its own. A possible mismatch is never a reason to avoid
the component.

The embedded server is the component, so it never takes the route built for
installations without it. When a bridge command is missing or refused there,
the tool fails and names the command; it does not answer from Core's REST or
WebSocket API instead. A function that exists only for installations without
the component carries `no_component_only` (`tools/no_component.py`), which
raises in embedded mode, and the unit suite fails a test in which such a
function runs while the component is served. A standalone, Docker or app
server takes that route only on an installation without the component, and
where the route returns less it carries the install warning (install the
component, or add or enable its File & YAML Tools entry). An installed
component that is outdated or fails a command is an error there too; the
opt-in `legacy_component_fallback` only turns on the unsupported, frozen routes
(see the [component guide](custom-component.md#compatibility)).

Both routes are native: the component bridge whenever the component is
installed, Core's REST/WebSocket API on an installation without it, and either
one over a copy in every case. Preserve native response fields and forward payload
fields instead of selecting a copied allowlist. Fetch metadata from the API that owns it; a current entity state is
not a substitute for recorder metadata. Use the result or readback of a
mutation when computing hashes, because Core may coerce values, add defaults or
generate fields. When a native read times out or its reply exceeds the
transport limit, surface the error; do not repeat the query on another
transport.

Preserve useful presentation behavior when removing copied schemas. Readable
field names and local event timestamps can be retained without duplicate aliases
or filtering out new Core fields. Decode compact omissions according to Core's
semantics, and test both native-data preservation and the user-facing result.

Native schema serialization is discovery, not validation: callable validators
cannot always be serialized. Label incomplete descriptions and call the original
validator when validating a proposal.

`core_contract.py` demonstrates this for energy and recorder requests. Its
command allowlist is a bridge permission boundary, not a field/type schema.
It looks up the running command's registered validator and never executes the
handler during validation. Actual operations retain their native endpoints and
permission checks. Unknown serializer constructs remain explicitly incomplete.

An integration's own `<domain>/` WebSocket commands, the API its panel uses,
are listed through the component, which reads Core's registry
(`hass.data["websocket_api"]`) and serializes each command's registered request
schema; a command registered without fields (schema `False`) is described with
Core's `BASE_COMMAND_MESSAGE_SCHEMA`. A call is sent over WebSocket as given:
Core validates it against that schema before the handler runs, so the tool
passes Core's error through instead of validating first.

A config entry's `options` are read through the component's `config_entries`
command, which returns Core's entry row with the stored mapping. Core's REST
and WebSocket entry reads carry no `options` and Core has no read API for
them, so without the component `ha_get_integration` returns entries without
`options` and, where options were asked for, says so in `warnings`. It opens no
flow: an options flow's first step is the integration's own code and may act
(#2987), so `ha_set_integration` opens the form, as the frontend does when the
user chooses Configure.

Where Core ships its own tool or presentation for something a tool does, the
component calls it instead of the server rebuilding it. Core's LLM tools are
called in process through Core's LLM API (`llm.async_get_api` with
`LLM_API_HOME_ASSISTANT`, then `async_call_tool`), which works with no
`mcp_server` entry and no conversation agent. What must never be required is
Home Assistant's own MCP server being set up: a tool does not reach Core
through it. Core's answer is returned whole. What Core does not present is
added beside its keys by the component, from Core's translations; nothing of
Core's is renamed, flattened or filtered on the way. An installation without
the component gets what Core's REST or WebSocket API serves, as served, and a
warning that the rest needs the component.

Home Assistant's flows (config, options, reconfigure, subentry, a Repairs fix
flow) are answered one step per tool call, as the frontend's dialog runs them:
the tool returns Core's step and its `flow_id`, takes that one step's answer,
and returns Core's next step (`integration_flow_steps`). The component's
`ha_mcp_tools/flow_step` bridge starts, answers,
inspects and aborts a flow with Core's own flow tools (`config__start_flow`,
`config__configure_flow`, `repairs__start_fix_flow`,
`repairs__configure_fix_flow`), so the step's fields, texts, errors and
refusals are Core's. Do not pack a flow's steps into one payload or
walk it on the server: which step follows, what a form declares and what is
valid are Core's to say, so a key a form does not declare is sent and refused
by Core. A caller that already knows a flow's forms may pass their answers as
an ordered list: each is sent, unchanged, as the answer to the step the flow
is then at, the call stops at the first one Core refuses, and no key is moved
from one answer to another. The forms after the first are not learned by
walking the flow either: for a flow Core declares as a mapping of steps (most
helper flows) the component's `ha_mcp_tools/flow_outline` bridge reads that
declaration from the loaded handler on every call,
and a form response lists them as `later_forms`; a form or next step Core
computes from the answers is marked as such, never evaluated or copied.
A `flow_id` continues only the flow opened for
the call's target, judged by Core's own record of the flow, which the bridge
returns with every step. Without the component, the server remembers the
flows it opened, a flow Core lists in `config_entries/flow/progress` (the
flows no user started) is bound from that row, and any other is refused. The
one thing the dialog does that Core does not is post back the values an edit
form shows. An options flow replaces what is stored with what a submit
carries (other edit flows store what their integration writes), and Core's own
flow tool sends a partial answer as given, so a one-field edit can reset the
fields left out. A submit to a form that edits something existing therefore
goes over the values the form shows (`config_entry_flow_form`). A step Core
returns is returned whatever its type: a progress step is not waited on, and
an abort's reason is not classified.

What an integration stores need not look like what its form takes, and a form
drops the answers its other answers hide. Stored options or subentry data go
back through `hass.config_entries` with the version they were stored under, so
Core migrates an older one; do not answer a form with them where that is
possible. A flow can also do more than store its answers (a group hides its
members): do that part with the integration's own code.

Some API meanings are not discoverable as schemas: Core declares Energy
statistic references as plain strings. The optional metadata enrichment uses
Core's `stat_*` / `included_in_stat` naming convention; it is not an authoritative
reference catalog for hypothetical differently named future fields. Preserve
the complete native preferences regardless, and do not turn ordinary strings
that happen to match statistic IDs into asserted references.

## Frontend-only rules

Some rules and data exist only in the frontend's JavaScript. Take them from
the installed build (`hass_frontend`) instead of rewriting them in Python, on
the component's page host (`page_host.py`): a page with the frontend's own
module runtime and polyfills, which loads a frontend page, dialog or module by
the path of its source file in the frontend repository (from the build's
source maps). A tool that is called often reads it as a `PageReader` on the one
page all of them share (`shared_page`), which stays loaded for a minute; one
that is rarely called makes a `HostedPage` of its own and closes it.

Show the page or dialog a user would open, with Core's data. It asks Core
through Core's own WebSocket commands, as the calling user, whatever the page
asks while it is shown; once the caller acts on it (`__acting`), or for a page
shown with `nothing_asked`, its requests are recorded, never sent. Read what it
shows or hands its elements; click its button and take the command it would
send. Where no page shows what the tool returns, call the module's own export
on Core's data. A build shortens most export names and keeps a few: an export
whose name the build keeps is used by that name, any other is the one that
answers a sample as the rule does (`__export`), never one picked by its code.

Use only what the frontend offers its own app: a module's named export, an
element's public properties, events and Lit contexts, or what it renders. Never
use a private `._member`, a regex or a snippet test on the minified source, or
an expression cut out of it: those are handwritten copies of how the frontend is
built inside, and the next release breaks them. Frontend 20261223.0 did: pages
that took a `hass` property ask for contexts there, and `ha_search` failed
outright. The `frontend-internals` rule of the native-contract check fails a new
one. A tool whose page does not run answers from Core and says what is missing.

A build that lacks the module (an older frontend) answers that it lacks it,
and a page that changed so much that the read finds nothing answers that an
HA-MCP update is needed; neither answers with a guess.

A frontend rule is kept as a Python copy only when all of these hold. It only
reads: nothing is written, refused or judged valid by it, so a copy that falls
behind the frontend returns another answer and breaks nothing. Running the
frontend's own code for it costs a caller seconds, measured on a live
instance. A unit test compares the copy with the installed frontend's own
result on the same data, so a frontend release that changes the rule fails a
test. A maintainer approves each copy. The quick bar's entity search
(`quick_bar_search.py`, #3590) is the one such copy.

## Frontend and custom-card semantics

Dashboard configuration has no Core schema. Its meaning lives in the
installed frontend's card implementations and editors, and in each loaded
custom card. The owner of a key such as `card`, `cards` or `styles` is the
card that reads it; `custom:button-card` keeps CSS lists under `styles.card`,
and a stack keeps child cards under `cards`.

- Read card forms and field types from the installed frontend
  (`custom_components/ha_mcp_tools/card_definitions.py`). What a save reports
  about a card is what the frontend shows for it, passed through: the error
  card its `createCardElement` makes, and the warnings and errors of its card
  editor (`hui-card-element-editor`), both run on a page that holds the saved
  dashboard, Core's states of the entities it names, the frontend's extra
  modules and the dashboard's resources (`card_page.py`). A custom card's child, which that card fills in, is only
  looked up by type. Where a card cannot be inspected (no component, a
  resource that did not load on the page, a card that needs browser APIs or
  does not answer), the save says so.
- Nested-card discovery for search and checks is a heuristic over the keys
  HA's own container cards use. Document it as discovery; never present it
  as a frontend contract, and never add per-card exceptions to it.
- A search or save warning may describe only what HA-MCP could not read
  ("not searched as cards") or what the frontend or the card reported.
  Never call a configuration malformed, misshapen or in need of repair
  because it did not fit a handwritten shape rule (issue #2729).
- Test against real frontend and custom-card behavior, including valid
  configurations that reuse container names for ordinary options.

## Preserve independent safeguards

Keep read-only gates, optimistic hashes, duplicate guards, query bounds,
pagination and protected command envelopes. An empty statistics-type list is
rejected by the wrapper because it requests timestamps without any values. Name these as HA-MCP policies,
not Core validation rules. Generic native options must not override the entity,
time or response-size inputs that the wrapper has already bounded.

A safeguard protects a write, bounds a read's workload or enforces a
permission. A check that refuses input Core accepts is not one for that
reason alone: where no real client or installation reaches the case it guards,
it is a handwritten rule, and it is deleted with its test. A configuration Home
Assistant cannot load is such a case: report Home Assistant's error, and do not
make a tool work around it.

HA-MCP estimates recorder scans as a safety policy. Core aligns calendar
periods inside its query and, since 2026.12, exposes per-entity and
per-statistic row counts through `recorder/database_usage`: whole-table
counts, not counts for a time window, so they do not replace the estimate.
Keep this conservative model explicit, fail closed for periods it cannot
estimate, and compare it against live Core queries. Do not disguise it as a
complete list of valid Core periods. Disabling this operator-controlled guard
still leaves Core responsible for request validity.

Without the component, retain native endpoints and disclose what cannot be
discovered or prevalidated. An energy dry run without the bridge is
an unvalidated preview, never “shape OK.” `energy/validate` examines persisted
state; it does not establish the semantic validity of a proposed configuration.
Core has no conditional energy save API, so snapshot hashes provide optimistic
conflict detection, not transaction isolation from native writers.

## Tests that catch drift

Exercise real Core through the MCP tool in E2E, including rejection paths and
fields that previously disappeared. The E2E lanes run with the component, with
the server entry only and without the component; a frozen no-component route
gets no new test of its own. Compare normalized save results with readback.

Unit tests should prove that future fields/types reach Core and native response
fields survive. Their replies come from Core, through the `core_client`
fixture, never from a dict typed into the test; the
[unit-test rules](../../tests/AGENTS.md#unit-tests-run-on-real-home-assistant-core)
own the detail. One function replaced on a real Core module may prove
delegation; do not reproduce the energy schema in fixtures and then use those
fixtures to claim Core parity.
When touching a wrapper, audit its whole request, validation, response and
metadata path. Correct related duplicated contracts in the same change.

`scripts/native_contract_ratchet.py` holds the line in Fast Checks: a new or
edited handwritten Core value, string list, server-side refusal, refusal judged
against something read, result prose or answer thrown away fails unless it is HA-MCP's own vocabulary or policy, passes on or
discloses what Core sent, or is a call with no answer to return, with a reviewed reason; a pull request that changes
a file converts every copy grandfathered in it, except in the frozen
no-component routes and except a listed thrown-away answer. What the check finds is replaced with what Home Assistant
serves. Where Home Assistant serves nothing to replace it with, and it guards a
case no real client or installation reaches, it is deleted with its test, not
kept as an exception. The
[development reference](development.md#code-quality) describes the lists.
