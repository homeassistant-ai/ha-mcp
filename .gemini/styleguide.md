# ha-mcp Code Review Guidelines

[`AGENTS.md`](../AGENTS.md) is the canonical repository entry point and owns
agent behavior, permission, testing, scope, and workflow rules. This document
owns code-level conventions and review criteria that agents load when they are
changing or reviewing code. Keep a rule in one owner and link to it elsewhere;
if this file and `AGENTS.md` conflict, follow `AGENTS.md` and repair the
duplicate guidance in the same change.

## Project Context

**ha-mcp** is a Model Context Protocol (MCP) server that enables AI assistants to control Home Assistant smart homes. It provides tools for entity control, automations, device management, and configuration via Home Assistant's REST and WebSocket APIs.

**Key Technologies:**
- Python 3.14, FastMCP framework
- Home Assistant REST API & WebSocket API
- MCP Protocol (Model Context Protocol)
- Architecture: Tool registry with lazy loading, service layer pattern, WebSocket state verification

**Code Organization:**
- `src/ha_mcp/tools/` - MCP tools (auto-discovered; current count: `site/src/data/tools.json`)
- `src/ha_mcp/client/` - REST and WebSocket clients
- `tests/src/e2e/` - End-to-end tests with real Home Assistant instance
- `tests/src/unit/` - Unit tests on real Home Assistant Core

## Test Coverage Requirements

The behavioral decision about when to write and run tests is canonical in
[`AGENTS.md` → Testing and verification](../AGENTS.md#testing-and-verification).
Reviewers use the severity guidance below to assess whether a change satisfies
that policy.

Apply the [live-review procedure](../docs/agents/github-workflow.md#live-testing-in-pr-reviews)
when assessing live evidence and review completeness.

Flag missing coverage as HIGH severity when the root policy requires it. If the
change's scope or an allowed exception is unclear, flag test adequacy as MEDIUM
severity for manual verification.

**Test locations:**
- E2E tests (tool wiring and real Home Assistant behaviour): `tests/src/e2e/`
- Unit tests (logic, on real Home Assistant Core): `tests/src/unit/`

Check new and changed tests against the
[test design rules](../tests/AGENTS.md#test-design-rules).

## Exception Handling in Test Polling Loops

Boot-phase verification helpers and async polling loops in `tests/src/e2e/` use **narrow `except (Specific1, Specific2, ...)` clauses + debug-level logging** for expected transient failures. Catch only the exception classes the polling target legitimately raises — e.g. `(requests.exceptions.RequestException, json.JSONDecodeError)` for direct HTTP polling, or the `_POLLING_TRANSIENT_ERRORS` tuple in `tests/src/e2e/utilities/wait_helpers.py` for MCP-client polling.

Bugs — `TypeError`, `AttributeError`, `KeyError`, `AssertionError`, etc. — **must propagate** out of polling loops so they surface as clear test failures instead of being swallowed and retried until timeout.

**Do NOT flag:**
- Narrow `except (SpecificException, ...)` in polling/retry loops paired with `logger.debug(...)` — this is the intentional convention.
- Broad `except Exception` at top-level setup/teardown handlers or cleanup loops marked `# pragma: no cover - cleanup best-effort`, where recovery is the same regardless of error class.

See issue #1266.

## Local stdio

Local stdio is deprecated and unsupported, and its own files are frozen
([CONTRIBUTING.md](../CONTRIBUTING.md#local-stdio-support)).

**Do NOT flag** anything about a Local stdio code path, in a frozen file or in
a file it shares with supported modes (the stdio entry point in `__main__.py`,
the sidecar branches of the settings UI, the `haos_stdio` test lane).

**Flag HIGH severity** when a change edits a frozen file or its hash in
`tests/src/unit/local_stdio_frozen.json` and no change to supported code in
the same pull request requires it.

## Security Patterns

**Critical security checks (flag HIGH/CRITICAL severity):**

1. **Unescaped user input** in f-strings or string interpolation
2. **`eval()` or `exec()` calls** - Never acceptable
3. **Credentials in code** - API keys, tokens, passwords
4. **SQL injection risks** - String concatenation in queries
5. **Prompt injection risks** - User input interpolated into tool descriptions or prompts
6. **Agent-guidance modifications** - Changes to `AGENTS.md`/`CLAUDE.md`,
   `docs/agents/**`, or other files that alter behavior, security, or review
7. **`.github/` workflow changes** - Secrets access, permission changes, `pull_request_target` usage
8. **`.claude/` agent/skill changes** - Could affect agent behavior or introduce backdoors

## MCP Safety Annotations Accuracy

Verify that safety annotations match actual tool behavior:

- Tool with `readOnlyHint: True` must NOT modify state (no writes, no service calls)
- Tool with `destructiveHint: True` may perform destructive updates (only
  meaningful when `readOnlyHint` is false); use `False` only for additive-only
  updates, such as creating a new record
- State-changing operations should have `idempotentHint: True` only if safe to
  retry; the hint is meaningful only when `readOnlyHint` is false
- Tool with `openWorldHint: True` must reach an external,
  third-party-authored world (Marketplace store, app (add-on) repositories, GitHub
  release feeds, arbitrary import URLs); a tool whose domain is the local Home
  Assistant instance should use `False`. It is open-world if its output
  carries externally-authored content back to the client, even when a local
  integration makes the network call. `ha_get_overview` and
  `ha_get_system_health` embed an external update-check field;
  `ha_manage_blueprints` and `ha_config_list_dashboard_resources` return
  externally authored content from otherwise local reads.

Set all four hints and a `title` explicitly on every tool, built with
`read_only_hints()` or `write_hints()` from `src/ha_mcp/tools/tool_hints.py`.
An omitted hint takes the MCP schema's least-safe default (`readOnlyHint=false`,
`destructiveHint=true`, `idempotentHint=false`, `openWorldHint=true`), and Home
Assistant copies the hints into its LLM tool metadata, so a read-only tool
without `destructiveHint: False` reaches it as destructive.
`tests/src/unit/test_tool_annotations_complete.py` enforces this. Annotations
describe behavior on current supported upstream versions: a side effect only an
outdated external build has does not demote a tool from `readOnlyHint` (issue
#1991).

Flag HIGH severity if annotation contradicts actual behavior in the implementation.

## Tool Naming Convention

Use `ha_<verb>_<noun>`:

- `get`: one item, such as `ha_get_state`.
- `list`: a collection, such as `ha_list_services`.
- `search`: a filtered query, such as `ha_search`.
- `set`: create or update, such as `ha_config_set_helper`.
- `delete`: delete a dashboard, config entry, or file.
- `remove`: remove a registry item.
- `call`: execute an operation.
- `manage`: one interface intentionally combining multiple operations.

Grouped families may insert a namespace:
`ha_<namespace>_<verb>_<noun>`. Established namespaces include `ha_config_*`
and developer-mode-only `ha_dev_*`.
`ha_dev_*` tools register only when `enable_dev_mode` is enabled in the
Developer section of the web settings UI's Server Settings tab.

Accepted natural-name exceptions are:

- `ha_restart`, `ha_reload_core`, `ha_eval_template`
- `ha_report_issue`
- `ha_read_file`, `ha_write_file`, `ha_search`

When no verb fits, update this list rather than forcing an inaccurate name.
This section is the single source of truth for tool naming.

Flag MEDIUM severity if a tool name violates these rules.

## Tool File Organization

New tools belong in `src/ha_mcp/tools/tools_<domain>.py` with a
`register_<domain>_tools()` function. The registry auto-discovers it; do not
add manual central registration.

`@tool` from `ha_mcp._vendor.fastmcp.tools` must be the outermost decorator, above
`@log_tool_usage`, so the final method keeps `__fastmcp__`.
`register_tool_methods()` discovers decorated methods and adds them to the
server.

Numeric parameter bounds use `ge=`/`le=`, never `gt=`/`lt=`: Core re-emits
LLM-API tool schemas with exclusive bounds in Draft-4 form, which the Anthropic
API rejects for the whole request, so one such bound breaks every conversation
turn (#2361). Pick an inclusive floor below any usable value.
`tests/src/unit/test_tool_schema_exclusive_bounds.py` enforces this for the
registered tools only; a schema built outside the registry (the search
transform's meta-tools) has no test.

```python
from typing import Any

from ha_mcp._vendor.fastmcp.tools import tool

from .helpers import log_tool_usage, register_tool_methods
from .tool_hints import read_only_hints


class DomainTools:
    def __init__(self, client):
        self._client = client

    @tool(
        name="ha_<verb>_<noun>",
        tags={"Category Name"},
        annotations=read_only_hints("<Verb> <Noun>", open_world=False),
    )
    @log_tool_usage
    async def ha_<verb>_<noun>(self, param: str) -> dict[str, Any]:
        """<Action verb> <what the tool does in one sentence>."""
        ...


def register_<domain>_tools(mcp, client, **kwargs):
    register_tool_methods(mcp, DomainTools(client))
```

## Structured Error Responses

Tool-level failures raise `ToolError`, which sets MCP `isError=true`.
Batch-item failures inside a successful result array are the only exception.
Never return a plain error dictionary from a tool-level failure.

Use the helpers in `errors.py` and `helpers.py`; do not construct raw error
payloads. In exception blocks, `exception_to_structured_error()` raises by
default:

```python
from ha_mcp._vendor.fastmcp.exceptions import ToolError

from .helpers import exception_to_structured_error

try:
    ...
except ToolError:
    raise
except Exception as exc:
    exception_to_structured_error(
        exc,
        context={"entity_id": entity_id},
        suggestions=["Verify the entity exists"],
    )
```

The explicit `except ToolError: raise` guard is required when the `try`
body may call `raise_tool_error()` or a validation helper; otherwise a broad
handler remaps the intentional error to `INTERNAL_ERROR`.

For validation, call
`raise_tool_error(create_error_response(ErrorCode.VALIDATION_INVALID_PARAMETER, ...))`.
`client.run_ws_command()` returns Core's `result` and raises Core's refusal as
`HomeAssistantCommandError`. Let it propagate, so the error carries Core's code
as `ha_error_code`, or catch it on purpose: `raise_core_refusal()` adds what
failed, context and suggestions; `read_or_warn()` serves a read the answer can
do without and warns with Core's code; branch on `.code`, never on the text.
Never turn a refusal into an empty answer. Batch items may append `create_error_response(...)` without
raising. Use `raise_error=False` only when the payload must be adjusted before
raising, and never add timezone metadata to errors.

`exception_to_structured_error()` classifies 404, authentication, and timeout
exceptions. Its `context` is functional: an `entity_id` can produce
`ENTITY_NOT_FOUND`, while `operation` and `timeout_seconds` describe a
`TimeoutError`. Available constructors are `create_error_response`,
`create_entity_not_found_error`, `create_connection_error`,
`create_auth_error`, `create_service_error`, `create_validation_error`,
`create_config_error`, and `create_timeout_error`.

Flag HIGH severity when a tool returns a plain error, swallows `ToolError`, or
bypasses the shared structured-error helpers.

Guidance that earns its keep in the suggestions:

- A rejection for a missing or misplaced field says where the field goes
  (e.g. a config root key passed as a top-level argument is told it belongs
  inside `config`).
- When one call breaks several independent input rules, the rejection reports
  all of them in one response instead of one round trip each.


## Code Conventions

### MCP Tool Docstrings

These rules apply to the docstrings of tools the PR adds or changes, not to tools it leaves untouched.

**Flag MEDIUM severity when a new or modified tool docstring:**
- Does not start with an action verb (`Returns...` should be `Get...`; valid verbs: `Get`, `List`, `Search`, `Create`, `Update`, `Delete`, `Remove`, `Execute`, `Call`, `Manage`, or the tool's own verb when its name is an accepted natural-name exception, such as `Read` for `ha_read_file`)
- Is missing entirely or is still a placeholder
- References a non-existent tool (e.g., `ha_get_domain_docs` -- the correct name is `ha_get_skill_guide`). In any text of the server or component, a call written as `ha_name(param=...)` whose tool or parameter does not exist fails `tests/src/unit/test_tool_calls_in_texts.py`.
- Embeds a full parameter schema instead of deferring to `ha_get_skill_guide`
- Is a workflow-entry tool but gives no hint about the next natural tool to call
- Multi-line docstring does not follow this structure: (1) what the tool does, (2) when NOT to use it with preferred alternatives, (3) when to use it, and (4) caveats.
- Restates a fact that one of the tool's `Field(description=...)` strings already carries, or the reverse.
- Contains a parameter section (`Args:`, `Parameters`, `:param x:`). FastMCP parses it, publishes only the text before the first section it recognises as the tool description, and drops the rest; `tests/src/unit/test_tool_docstring_no_parameter_section.py` enforces this.

Add a `RELATED TOOLS` hint when the tool starts a workflow and the natural
next call is not obvious, such as `ha_search` leading to `ha_get_state`.
Add `EXAMPLES` when a tool has multiple modes or non-obvious parameters;
omit them when one required parameter makes the call self-evident. The
structure follows
[Anthropic's tool-definition best practices](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools#best-practices-for-tool-definitions),
which put a tool description at generally 3–4 sentences, more when the tool
is complex. A one-liner remains acceptable on a straightforward tool; do not
pad a simple tool's description to reach a sentence count.

State each fact once in the tool definition. What one parameter means, its
format, accepted values and effect belong in that parameter's
`Field(description=...)`, which is where Anthropic's examples place them; the
docstring carries what the tool does, when (not) to use it, how parameters
combine into modes, caveats and whole-call `EXAMPLES`. Both texts reach the
model in the same definition, so a copy in the other place adds tokens and
no information. Do not repeat types already present in the signature, Home
Assistant domain facts the model already knows, or motivational prose. State
consequences and permission prerequisites (admin token, developer mode) in
plain prose; the `readOnlyHint`, `destructiveHint` and `idempotentHint`
annotations carry side effects and retry safety, so do not restate those
with magic docstring keywords.

**Do NOT flag:**
- Concise one-liners on straightforward tools (progressive disclosure: brief by default)
- Missing examples on tools with obvious single-parameter calls
- Multi-line docstrings that stay focused and on-topic

Python type hints and async/await usage are canonical in [`AGENTS.md` → Code Conventions](../AGENTS.md#code-conventions); flag unannotated signatures outside `tests/` and inconsistent async/await for I/O.

## Documentation Standards

1. **Comments**: The rule is canonical in [`AGENTS.md` → Code Conventions](../AGENTS.md#code-conventions). Flag comments that restate what the code already says.
2. **CHANGELOG.md**: The root file is generated by semantic-release, and `homeassistant-addon/CHANGELOG.md` is written from it at release by `scripts/app_changelog.py` (see [`AGENTS.md` → Code Conventions](../AGENTS.md#code-conventions)); flag manual edits to either.
3. **Apps, not add-ons**: Follow the canonical terminology and identifier exceptions in [the development reference](../docs/agents/development.md#terminology-apps-not-add-ons). Flag MEDIUM severity when new user-facing text uses the retired product term by itself.

## Tool Tags and Return Values

Every tool needs a native FastMCP `tags={"Category Name"}`. Tags feed the
generated README table, `site/src/data/tools.json`, and the Home Assistant app
documentation. `sync-tool-docs.yml` regenerates them after merge; use
`python scripts/extract_tools.py` only when local generated output is needed.
The same run writes the tool count wherever the docs and the site state it
(`COUNT_SITES` in `scripts/tool_count_sites.py`), so a pull request that adds a
tool types no count anywhere; a new sentence that states the count gets an entry
there. The run also writes the stable release's minimum Home Assistant version
into the docs (`MINIMUM_SITES`); the site reads `hacs.json` itself. A pull
request that raises the minimum leaves the docs and the stable app's
`config.yaml` alone: the next stable release raises the app's, and the run
after it the docs.

A tool returns a dict of its result fields, which FastMCP sends as the MCP
result's `structuredContent`; failure is signalled by raising `ToolError`
(`isError: true`), not by a key. Put the result fields at the top level
(`{"success": True, "entity_id": ..., "state": ...}`), nesting them under a key
such as `data` only where the payload is one record distinct from the response
metadata, as `ha_config_set_helper` does. A tool returns one shape on every
branch (issue #1293).

`warnings` is always a top-level `list[str]`, omitted when empty. It is
never nested in a payload key and never represented by a singular `warning`
string. For a tool that builds its response on several branches, see
`config_helpers/schemas.py::HelperResponse` / `_helper_response` and
`tests/src/unit/helpers/test_helper_response_shape.py`.

## Tool Waiting Behavior

Tools wait for logical completion instead of returning on API acknowledgement
when a reliable completion signal exists. An optional `wait` parameter
defaults to `True`:

- Configuration operations poll until the entity is queryable or removed.
- State-changing service calls wait for their targets to report a state.
- Fire-and-forget automation triggers and external async operations return
  immediately.
- Query tools return immediately and do not expose `wait`.

Use the shared helpers in `src/ha_mcp/tools/ws_waiters.py`:
`wait_for_entity_registered()`, `wait_for_entity_removed()`, and
`wait_for_state_change()`. A service call through the component confirms all
its targets from Home Assistant's own events, so it needs none of them.

## Tool Consolidation and Module Size

When another tool fully covers a tool's behavior, remove the redundant tool and
update references rather than keeping it registered as a deprecation shim. Fewer, more distinct
tools improve model selection. Combine frequently chained operations when the
combined interface remains coherent.
This repository exceeds the
[10–20 tool range](https://ai.google.dev/gemini-api/docs/function-calling)
where selection accuracy degrades, so reducing count is a priority. See also
[Anthropic's tool-design guidance](https://www.anthropic.com/engineering/writing-tools-for-agents).

What counts as breaking is under [Breaking Changes](#breaking-changes). A rename
is not breaking, but a client keeps the tool list it fetched before
the update until its user refreshes it, and many never do. Keep the old name
callable for those clients without listing it: add a retired tool name to
`RENAMED_TOOLS` and a retired parameter name to `RENAMED_PARAMETERS` in
`src/ha_mcp/renamed_tools.py`. `RenamedToolAliasMiddleware` then serves the
call under the current name, sends the notice that makes some clients fetch
the list again, adds a warning with the refresh steps to the
result and logs the first use. Never declare the old name in the tool's schema
or register it as a second tool; either puts it back in `tools/list`. A tool
folded into another goes in `RENAMED_TOOLS` as well. Do not adapt its old
arguments to the tool that serves it now: the call is refused with a pointer to
the stale tool list (`_RETIRED_ARGUMENT_ADAPTERS` holds older folds and gets no
new entry). When that tool stood beside the retired one and does more,
add the retired name to `SETTINGS_NOT_INHERITED`, so that an approval or a
disabled state stored for it does not carry over. `RENAMED_PARAMETERS` takes only a pure rename: a parameter
whose meaning or format changed stays rejected, and the unknown-parameter
rejection names a stale tool list as the likely cause.

Module size is canonical in
[`AGENTS.md` → Code Conventions](../AGENTS.md#code-conventions). Flag a module
past about 1,000 lines that spans multiple concerns; the size alone is a
signal, not a mechanical limit.

## Context Engineering & Progressive Disclosure

This project follows [context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) and [progressive disclosure](https://www.nngroup.com/articles/progressive-disclosure/) principles:

**Review for:**

1. **Statelessness (HIGH severity if violated):**
   - Tools should NOT maintain server-side session state
   - Use content-derived identifiers (hashes, IDs) that clients pass back
   - Example: Dashboard updates use content hashing, not session tracking

2. **Validation delegation (MEDIUM severity):**
   - Home Assistant validates; keep tool parameters simple and pass values on for Core's coercion, defaults and validation
   - A tool-side check is an HA-MCP safeguard (see [Native Core contracts](#native-core-contracts)), never a copy of a Core rule

3. **Progressive disclosure (flag if violated):**
   - Tool descriptions should be concise, NOT embed full documentation
   - Hint at documentation tools for complex schemas
   - Error responses guide next steps where Home Assistant's own message does not (a `suggestions` array; [when and how](../docs/agents/native-core-contracts.md#decide-on-the-code-not-the-wording))
   - Return essential data only - let users request details via follow-up tools; what is left out of Home Assistant's answer is disclosed, never dropped silently

4. **When tool-side logic IS valuable:**
   - Parsing JSON strings from MCP clients that stringify arrays
   - Combining the Home Assistant calls one logical operation needs, such as a write and its readback; never rebuilding on the server what Home Assistant does not serve

## Breaking Changes

A change is BREAKING only if it removes functionality that users depend on.

**Breaking Changes (flag CRITICAL):**
- Deleting a tool without providing alternative functionality elsewhere
- Removing a feature that has no replacement in any other tool
- Making something impossible that was previously possible

**NOT Breaking (these are improvements - encourage them):**
- Tool consolidation (combining multiple tools into one)
- Tool refactoring (restructuring how tools work internally)
- Parameter changes (as long as same outcome achievable)
- Return value restructuring (as long as data still accessible)
- Tool or parameter renaming; the retired name stays callable through the
  alias tables described under
  [Tool Consolidation](#tool-consolidation-and-module-size)

**Rationale:** Tool consolidation reduces token usage and cognitive load for AI agents. Refactoring improves maintainability. Only flag CRITICAL when functionality is genuinely lost forever.

## Accessibility (web UI)

Both rendered surfaces — the Astro docs site (`site/`) and the app settings UI (`src/ha_mcp/settings_ui/__init__.py` + `settings.css` / `settings_js/`) — follow the conventions from #1574/#1596, anchored in CI by the `site-checks` job (`astro check`, `eslint-plugin-astro` + `jsx-a11y`, and an axe-core audit over the built pages — all blocking).

**Flag MEDIUM severity when a change:**

- Adds a blanket `aria-label` to an element that already has visible text. Accessible names come from native semantics first — real `<button>` / `<a>` / `<label>` / `<h*>` with visible text, or `<fieldset>` + `<legend class="visually-hidden">` for grouped controls. Reach for `aria-label` only when there is no visible text (e.g. an icon-only button).
- Drops or omits a landmark: each page needs one `<main>` (the skip-link target) and `<nav>` for navigation (a second nav on the same page needs a distinguishing `aria-label`); page content should sit inside a landmark.
- Removes the skip-to-content link or its `#main-content` target.
- Builds a tab UI out of bare `<button>`s. A real tab strip uses `role="tablist"` / `role="tab"` / `role="tabpanel"` with `aria-selected`, `aria-controls`, `aria-labelledby`, roving `tabindex`, and Arrow/Home/End keyboard support (see the settings UI tablist).
- Updates a status/feedback region without announcing it: status spans carry `role="status"` + `aria-live="polite"`, switching to `role="alert"` / `aria-live="assertive"` on the failure path.
- Skips a heading level (e.g. `<h2>` straight to `<h4>`). Keep levels ordered; use Tailwind size classes for visual size, not the tag level.

**Theme / contrast tier model (#1574):** theme (`data-theme` auto/light/dark), contrast (`data-contrast` normal/high) and shade (`data-shade`) are set on `<html>` pre-paint and mirrored between the docs site and settings UI (parity enforced by `tests/src/unit/test_anti_fouc_parity.py`). Keep new preferences in this tier model, apply them on both surfaces, and preserve the 4.5:1 custom-color contrast warning.

## Addressing CodeRabbit Reviews

Every CodeRabbit finding is addressed, including the *Outside diff range* and
*Nitpick* findings collapsed inside review bodies, which open no thread. The
[GitHub workflow reference](../docs/agents/github-workflow.md#review-comments)
has the full-body sweep.

## Suggestions and Scope

Scope is the PR author's call, not the reviewer's (bot or human); the author-side rule is AGENTS.md § *Boy Scout Rule — Handling Discovered Improvements*. Raise every legitimate finding in the review, with a code suggestion where it fits, and never file a follow-up issue or PR. Never label one "for a future PR", "post-merge follow-up" or "nice to have"; if it may be out of scope, say why and let the author decide.

## Native Core contracts

Read and write wrappers follow the [native Core contract guidance](../docs/agents/native-core-contracts.md). Native covers Core, the frontend, Supervisor and the hassio proxy alike. The `ha_mcp_tools` component is the in-process route to Core's own objects and to the installed frontend build, served by either of its config entries (the embedded server has it without the File & YAML Tools entry). Domain validation stays in Core; name wrapper safeguards and incomplete schema descriptions as such, never as Core's validation.

Flag:

- A hand-copied Core or frontend rule, field list or accepted-value set on the server side or in the component, whether or not the change touches the component. The fix reads it from Home Assistant: Core's REST or WebSocket API where that serves it, otherwise the component (Core's objects in process, or the installed frontend build for a rule only the frontend holds). The one exception is a copy of a frontend rule that meets the conditions under [Frontend-only rules](../docs/agents/native-core-contracts.md#frontend-only-rules).
- A rework that keeps the tool on the native path it uses today without comparing the others (Core REST vs WebSocket, Supervisor vs Core). The current transport, parameters and response shape are not constraints, and every capability an agent has today stays reachable.
- A bridge that works only while the File & YAML Tools entry is present.
- A new no-component route, or new behaviour, an option or a refinement (more fields compared, more of what it missed named) on an existing one; such an installation gets a hint that the feature needs the component. A no-component route is code that serves only an installation without the component (the **Absent** case in [compatibility](../docs/agents/custom-component.md#compatibility)); the opt-in `legacy_component_fallback` also turns it on, unsupported and frozen, for an outdated or failing one. It never runs in the embedded server. A read or write every installation sends straight to Core, the embedded server included, is not one: do not flag a change to it for reaching installations without the component, and do not ask for it to be gated.
- A change that breaks a no-component route without deleting it. Do not raise a finding that asks for other work on one (a fix, a test, a refinement), nor one about a case that arises only with `legacy_component_fallback` on.
- An installed component that is outdated, or that itself fails or does not answer a command, answered from a no-component route instead of an error; [compatibility](../docs/agents/custom-component.md#compatibility) says what advice each case gets and which cases are not findings.
- Code or a test that keeps a mismatched server and component working (a request key or argument only the other version sends, a second code path, an automatic fallback): a version mismatch is not a supported installation. The version check and its update error are not this; the routes the opt-in `legacy_component_fallback` turns on are frozen like any no-component route.
- A call that hides Core's error, reports a skipped command as failed, treats startup as absence, or reports a saved write as failed. A malformed reply is an internal error to report.
- A result that drops or replaces what Home Assistant answered: an answer thrown away, or a field filled from the tool's own input where Home Assistant returned what it stored. HA-MCP's fields, hints and suggestions go beside Home Assistant's answer ([native contracts](../docs/agents/native-core-contracts.md#return-what-home-assistant-answered)).
- A dependency on Home Assistant's own MCP server being set up. Where Core ships its own tool for the job, the component calls it in process through Core's LLM API and returns its answer whole, with additions beside Core's keys.
- A Home Assistant flow walked from one packed payload. A flow is answered step by step with its `flow_id`: one step per call, or several from an ordered list of answers, each sent unchanged to the step the flow is then at.
- An error routed on its wording; route on its code, HTTP status or exception type. A wording test outside `error_wording.py` is a finding (`scripts/error_wording.py`).
- A change that adds its own tool's contract to the contracts document.
- A new entry in `tests/src/unit/native_contract_exceptions.yml`. `scripts/native_contract_ratchet.py` fails a new or edited handwritten copy, and an entry needs a maintainer's approval ([development reference](../docs/agents/development.md#code-quality)). Flag one whose expression is not HA-MCP's own vocabulary or policy, does not pass on or disclose what Core sent and is not a call with no answer to return, one that keeps a scope Core itself lists, and a frozen route whose call path does not show it serves only installations without the component.
