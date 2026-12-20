# Native Home Assistant contracts

Read this before changing tools that wrap Home Assistant APIs, whether they
read or write. Core owns its request schemas, defaults, conversions and
response fields. HA-MCP owns tool orchestration and safety policies.

Native covers Core, the frontend, Supervisor and the hassio proxy alike. A
migration rebuilds the tool on the native path that serves it best; the
transport, parameters and response shape the tool has today are not
constraints. When more than one native path exists (Core REST vs WebSocket,
Supervisor vs Core), compare what each accepts and returns (error text and
codes, contexts, fields) and build on the one that does more, keeping the other
only for a capability the first lacks. Every capability an agent has today
stays reachable; how the old tool reached it does not have to.

A tool not yet migrated under #2632 gets no piecemeal changes to its non-native
paths, and that includes bug fixes. The whole tool is redone when it is
migrated, so those changes would be thrown away when it is reworked. Fix a bug
in such a tool by migrating the affected path to the native approach this
document describes, not by patching it so it keeps working the old way.

This document holds the rules for building tools, not each tool's contract.
The tool-specific passages already here are worked examples of those rules.
A migration does not add a section for its own tool: the tool's contract lives
in its code, its `Field` texts and its tests, and a copy here only duplicates
them. Add a rule here only when later migrations need it, written as a general
rule rather than as one tool's behaviour.

## Decide on the code, not the wording

Route an error on its code, HTTP status or exception type, never on its
wording. Core, the Supervisor and the frontend reword messages between
releases, and a branch on the wording then stops firing without failing
anything. Pass the native code and message through to the caller, and add
suggestions on top of them.

Where the sender gives one code to several causes and nothing else tells them
apart, the wording test goes in `error_wording.py` (one in `src/ha_mcp`, one in
the component), under a comment naming the source that sends the text. `scripts/error_wording.py`
fails Fast Checks on a wording test anywhere else and has no list.

## Choose the authoritative path

The `ha_mcp_tools` component runs inside Core and gives tools such as
`ha_search` direct access to its registries, schemas, collections, flows and
processors. Prefer the component when in-process access adds a capability,
preserves Core behaviour the public API cannot express, or removes a copy of
Core logic. Use Core's REST or WebSocket endpoint directly when it already
provides the same behaviour and a new bridge would only relay the response.

Gate component bridges on the component's `capabilities` handshake. Update
the component producer, server consumer and capability gate in the same pull
request, on both component entry topologies.

The routes for installations without the component are frozen. What a tool
already does without the component keeps working, but such a route gets no new
behaviour, option or refinement (more fields compared, more of what it missed
named), and no tool gets a new one. A new feature or
option is built on the component only; an installation without the component
gets a hint or warning that the feature needs the component. Touch a
no-component route only to keep it working when the tool around it changes, or
to remove it. Otherwise it is left alone: it gets no fix, test, refinement or
review finding of its own.

A no-component route is code that serves only an installation without the
component: it runs when no component answers, and, with
`legacy_component_fallback` on, when an outdated or failing component is
treated as absent. A read or write that every installation sends straight to
Core's REST or WebSocket API, the embedded server included, is not one. It may
change, an installation without the component gets the change with everyone
else, and it is not gated on the component. When a tool gains such a route
that serves the embedded server without the component, delete the tool's
no-component route in the same change: the new route replaces it.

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

A change that does not touch the component is held to the same rule. Where a
Core rule or value is copied by hand on the server side, the fix reads it from
Home Assistant: Core's REST or WebSocket API where that serves it, otherwise a
component bridge to the actual Core schema, collection or flow, never a tidier
copy. Do not translate Core's validator into another handwritten validator, and
do not keep one because the WebSocket API cannot express what Core accepts:
that is exactly the case the component exists for. "It works without the
component" does not justify the copy; an installation without the component
gets less, and its route says so. The answer for a user who wants more is to
install the component.

Component and server release in lockstep at one version, and the component
contains the server build it runs, so a bridge and its consumer ship together.
A server and component of different versions are not supported; the
[component guide](custom-component.md#compatibility) says what the server
detects. A possible mismatch is never a reason to avoid the component.

The embedded server is the component, so it never takes the route built for
installations without it. When a bridge command is missing or refused there,
the tool fails and names the command; it does not answer from Core's REST or
WebSocket API instead. A function that exists only for installations without
the component carries `no_component_only` (`tools/no_component.py`), which
raises in embedded mode, and the unit suite fails a test in which such a
function runs while the component is served. A standalone, Docker or app
server takes that route only when no component answers at all, and where the
route returns less it carries the install warning (install the component, or
add or enable its File & YAML Tools entry). An installed component that is
outdated or fails a command is an error there too, unless the user turned on
`legacy_component_fallback` (see the
[component guide](custom-component.md#compatibility)).

Both routes are native, in this order: the component bridge when the component
answers, Core's REST/WebSocket API when no component answers, and either one
over a copy in every case. Preserve native response fields and forward payload
fields instead of selecting a copied allowlist. Fetch metadata from the API that owns it; a current entity state is
not a substitute for recorder metadata. Use the result or readback of a
mutation when computing hashes, because Core may coerce values, add defaults or
generate fields.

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

`websocket_api/logbook.py` is the same pattern for logbook. The component runs
Core's own `EventProcessor` with the REST view's flags (`timestamp=False` for
ISO `when`, `include_entity_name=True`) plus the `logbook/get_events` filter
set, so names, context fields and the row shape come from Core instead of a
copied `EntityNameCache`. The server prefers the bridge and keeps Core's REST
(`/api/logbook`) and WebSocket (`logbook/get_events`) reads as the explicit
component-absent fallbacks — a `device_id` request needs the WebSocket path
there because REST has no device filter. If a native read times out or its
reply exceeds the transport limit, surface the error without repeating the
Recorder query on another transport.

`ha_restart` forwards Core's restart schema (`safe_mode`) and leaves the
refusals to Core. The embedded server is the exception: it replies before the
restart fires, so a Core refusal would reach nobody. There it reads what Core
would refuse on before replying: the config check, `recorder/info`'s
`migration_in_progress`, and `backup/info`'s `state` (any value but `idle`, the
same test the frontend's restart dialog applies). When the recorder or the
backup manager does not answer, it says so in `warnings` instead of claiming
the check passed.

`ha_call_event` prefers the component's `ha_mcp_tools/call_event` bridge
(capability `call_event`). The bridge reads `hass.bus.async_listeners()` and
calls `hass.bus.async_fire()` in one pass, returning the event's context and
the exact-event and `MATCH_ALL` listener counts. Without the component the tool
fires Core's WebSocket `fire_event`, which returns the same context; listener
counts come from `GET /api/events` before the fire. `state_changed` stays on the
REST `POST /api/events/{event_type}` route because only `APIEventView` rebuilds
its `old_state`/`new_state` dicts into State objects. A WebSocket command that
provably was not sent falls back to that REST route and says so in `warnings`;
a timeout or dropped socket after the send returns `partial` rather than an
error that invites a retry. `context_id` is the event context's `id`; an
automation triggered by the event records it as `parent_id` in its trace.

Todo item adds, updates and removals by name prefer the component's
`ha_mcp_tools/todo_item` bridge (capability `todo_item`). It resolves an item
value with Core's own `_find_by_uid_or_summary`, calls Core's todo services in
process (so their schema, feature checks and context apply) and reads the
stored rows back from the list entity. An update goes by the uid it resolved,
and the bridge refuses the update when an item listed before it is named after
that uid, since Core would change that item instead. An update that also moves
the item hands the bridge the uid to put it below: the bridge checks the list's
reorder feature first, writes the update on the order Core resolves it in, then
moves the item by uid as `todo/item/move` does, and a move that fails after the
update says the update was applied. It also refuses a write to an unavailable
list (see below). Only Core's schema and validation errors that left the rows
unchanged come back as a refusal; any other error leaves the outcome unknown. A
restore hands it the snapshot's `due`, and it picks `due_date` or
`due_datetime` with Core's own date validator. Without the component the tools
call Core's todo services through WebSocket `call_service`, so Core's schema
rejections reach the caller with their text (the REST service endpoint answers
them with a bare 400); on that path a move goes to `todo/item/move` before the
update. A move alone takes `todo/item/move` and `remove_completed` takes Core's
`remove_completed_items` on both paths.
`ha_get_todo` filters with `todo.get_items`. Core's services skip an
unavailable list, answering a write with success and `todo.get_items` with no
match, so the tools refuse a write to one and read its items with
`todo/item/list`, which still answers for a loaded list entity. A list that
Core holds only as its `restored` placeholder state (no loaded entity, for
example while its integration is not set up) is refused, as `todo/item/list`
answers it with "Entity not found"; a restore to it is refused as not applied.
With auto-backup on, the tools back up each item an update or a removal
changes, under its uid (its summary when it has none). A todo item backup
restores an edited item with `todo.update_item` under its uid, which the safety
backup and the diff also follow. The snapshot holds no position and Core's
services cannot set a uid, so a removed item comes back through `todo.add_item`
with a new uid, at the place the list gives new items.

The automation config tools prefer the component's
`ha_mcp_tools/automation_config` bridge (capability `automation_config`).
Its `validate` runs Core's own automation validator in process and answers
Core's validation status and humanized error (and, from Core 2026.12, the
located `errors` list Core's config view returns), so a config Core would refuse
is refused before the write, naming the section Core failed on. Its
`describe` returns Core's registered trigger or condition descriptions;
when Core's error names an unknown trigger or condition key, the closest
live keys and the matched description come from there, never from a
hand-kept list. Its `lookup` returns the automation's entity registry row
(the row `config/entity_registry/get` sends), whether Core has loaded the
automation (`loaded`), the load failure Core recorded in its
`{entity_id}_validation_*` repair issue, and the entities, devices, areas,
floors, labels and blueprint Core says the automation references. References
are None while Core has not loaded the automation (disabled, or it failed to
load), and the get tool's `warnings` says so; the unavailable placeholder
entity Core adds for a failed automation, whose reference readers answer
empty sets, counts as not loaded. Without the component the config goes to
Core's REST config endpoint and its 400 text leads the error; WebSocket
`validate_config` then names the failed section, the closest keys come from
the first event of `trigger_platforms/subscribe` or
`condition_platforms/subscribe`, the registry row from
`config/entity_registry/get` and the load failure from
`repairs/list_issues`. Core serves no references over its API there, so the
get tool carries Core's `search/related` answer as `related` instead and
`warnings` says so: the Related set the frontend shows, which also holds the
devices, areas, floors and integrations of what the automation uses and the
members of groups, scenes and scripts it names, so it stays apart from
`references`. On both paths the
config reaches Core as written and Core's text is never rewritten: no root
key is pluralised, no alias or trigger key is required or renamed by the
tool. Core does its own renaming while it validates a write (Core's
backward-compat validators: `cv.renamed` for the root keys, the service
schema's own rename for `service`; both rename in place and the config view
stores that dict), so a body written with legacy keys is stored and read back
in Core's form; a trigger's `platform` key stays. The stored body comes from
REST `GET /api/config/automation/config/<id>`, which Core reads under its
mutation lock; WebSocket `automation/config`
returns the entity's `raw_config`, which stays stale until the reload after
a write completes. An `automation.x` entity_id resolves to its config id
through the entity registry first, so a registry-disabled automation, which
has no state, still resolves; the state's `id` attribute is the fallback.
`operation` is `created` when Core held no config under the id before the
write and `updated` otherwise, and an `automation.x` that does not resolve
is not found, never a create. Core's DELETE answers 400 "Resource not
found" for a missing id, which the remove tool reports as not found. An
automation the registry resolves but Core's config API answers "Resource not
found" for is defined in YAML or a package, outside `automations.yaml`; the
get tool returns the definition Core has loaded, and the set and remove tools
report it as CONFIG_NOT_FOUND. A config id with no
registry row returns the body Core stores under it, with `entity` None; only
an id Core stores nothing under is not found. References in a proposed
automation, script or scene come from the component's
`ha_mcp_tools/config_references` bridge (capability `config_references`):
Core's own validator runs on the config (blueprint inputs applied), Core's
`Script` and trigger/condition helpers collect its entities, devices, areas,
floors and labels as Core's automation entity does, and Core's state machine,
registries and services say which are missing (Core's match sentinels never
are). Each entity target also goes to Core's `async_get_services_for_target` /
`async_get_triggers_for_target` / `async_get_conditions_for_target`, the
lookups behind the editor's target pickers, and an entity Core does not offer
for its item is reported with what Core does offer (`offered`). The server
keeps no copy of these rules, and the check is advisory: when no component
answers, the check or its command fails, or Core refuses the config,
`validation.references_unchecked` says why nothing was checked and the write
goes on. An outdated component is the tool's error. The tools' own checks are HA-MCP
policies, not Core rules: the `config_hash` optimistic lock (required to
replace an existing item, with `force_replace` to opt out), the guard
against a config `id` passed without an entity_id, the config-`id` mismatch guard, write-mode exclusivity, keeping
the `enabled` and `category` parameters out of the stored config, blueprint
empty-list stripping, the best-practice checker and the reference
validator.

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
On an installation without the component, `ha_search` reads a flow
helper's config through its options flow only for Home Assistant's own helper
flows, the `core.helper` domains of `integration/descriptions`; a custom helper
integration's entry is matched on its title, its config is withheld as
`options_withheld: custom_integration` (the component's own marker), and the
result is `partial`.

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
`ha_mcp_tools/flow_step` bridge (capability `flow_step`) starts, answers,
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
helper flows) the component's `ha_mcp_tools/flow_outline` bridge (capability
`flow_outline`) reads that declaration from the loaded handler on every call,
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
an abort's reason is not classified. A backup restore is the exception to
one step per call: it replays a stored snapshot into the flow's forms and is
verified by readback.

Some API meanings are not discoverable as schemas: Core declares Energy
statistic references as plain strings. The optional metadata enrichment uses
Core's `stat_*` / `included_in_stat` naming convention; it is not an authoritative
reference catalog for hypothetical differently named future fields. Preserve
the complete native preferences regardless, and do not turn ordinary strings
that happen to match statistic IDs into asserted references.

## Frontend-only rules

Some rules and data exist only in the frontend's JavaScript. Read them from
the installed build (`hass_frontend`) through the component's
`frontend_build.py` instead of rewriting them in Python: find the webpack
module by strings its source must hold, run that module's own factory so its
exports keep their closures, and call the export on Core's data. The module's
imports are resolved one export at a time, so browser-only dependencies never
start. A build that lacks the module (an older frontend) answers that it lacks
it.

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
it is a handwritten rule, and it is deleted with its test.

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
edited handwritten Core value, string list, server-side refusal or result
prose fails unless it is HA-MCP's own vocabulary or policy, or passes on or
discloses what Core sent, with a reviewed reason; a pull request that changes
a file converts every copy grandfathered in it, except in the frozen
no-component routes. What the check finds is replaced with what Home Assistant
serves. Where Home Assistant serves nothing to replace it with, and it guards a
case no real client or installation reaches, it is deleted with its test, not
kept as an exception. The
[development reference](development.md#code-quality) describes the lists.
