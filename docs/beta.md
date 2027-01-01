# Beta Features

Feature flags gate some ha-mcp tools, and these tools are off by default. Turn them on in the web Settings UI, or with environment variables on installs without the app (add-on). Beta tools are still under evaluation. Based on field experience, they may change, become stable, or be removed.

## Current beta tools

| Tool | Toggle / env var | Description |
|---|---|---|
| `ha_config_set_yaml` | `enable_yaml_config_editing` (dev app Configuration tab); or web Settings UI master + sub-toggle; or `ENABLE_BETA_FEATURES=true` + `ENABLE_YAML_CONFIG_EDITING=true` env vars | Raw YAML editing of `configuration.yaml` and the package files Home Assistant loads for YAML-only integrations. |
| `ha_list_files` | `enable_filesystem_tools` (dev app); or web Settings UI master + sub-toggle; or `ENABLE_BETA_FEATURES=true` + `HAMCP_ENABLE_FILESYSTEM_TOOLS=true` env vars | List files in allowed directories. Requires `ha_mcp_tools` custom component. |
| `ha_read_file` | `enable_filesystem_tools` (dev app); or web Settings UI master + sub-toggle; or `ENABLE_BETA_FEATURES=true` + `HAMCP_ENABLE_FILESYSTEM_TOOLS=true` env vars | Read files from allowed paths. Requires `ha_mcp_tools` custom component. |
| `ha_write_file` | `enable_filesystem_tools` (dev app); or web Settings UI master + sub-toggle; or `ENABLE_BETA_FEATURES=true` + `HAMCP_ENABLE_FILESYSTEM_TOOLS=true` env vars | Write files to allowed directories. Requires `ha_mcp_tools` custom component. |
| `ha_delete_file` | `enable_filesystem_tools` (dev app); or web Settings UI master + sub-toggle; or `ENABLE_BETA_FEATURES=true` + `HAMCP_ENABLE_FILESYSTEM_TOOLS=true` env vars | Delete files from allowed directories. Requires `ha_mcp_tools` custom component. |
| `ha_manage_custom_tool` | `enable_code_mode` (dev app); or web Settings UI master + sub-toggle; or `ENABLE_BETA_FEATURES=true` + `ENABLE_CODE_MODE=true` env vars | Sandboxed Python "escape hatch". AI assistants use it to write, run, save, and delete custom tools when no built-in tool covers the request. Code runs in pydantic-monty (no filesystem, no network). The sandbox can call the HA REST API (`api_get`/`api_post`), send WebSocket commands (`ws_send`), call registered MCP tools (`call_tool`), or delete a saved tool (`delete_saved_tool`). Saved tools persist to disk via `CODE_MODE_SAVED_TOOLS_PATH` (defaults to `/data/saved_tools.json` in the dev app and to `.ha_mcp/saved_tools.json` under the Home Assistant config directory for the in-process server). |
| _(behaviour flag, no new tool)_ | `enable_lite_docstrings` (dev app); or web Settings UI master + sub-toggle; or `ENABLE_BETA_FEATURES=true` + `ENABLE_LITE_DOCSTRINGS=true` env vars | Replaces the docstrings on 15 heavy ha-mcp tools (`ha_config_get_automation`, `ha_config_set_automation`, `ha_config_get_script`, `ha_config_set_script`, `ha_config_get_scene`, `ha_config_set_scene`, `ha_config_list_helpers`, `ha_config_set_helper`, `ha_config_get_dashboard`, `ha_config_set_dashboard`, `ha_call_service`, `ha_config_set_yaml`, `ha_search`, `ha_manage_backup`, `ha_report_issue`) with shorter variants that defer schema and example detail to `ha_get_skill_guide` (or its `skill://` resource), except `ha_report_issue`, which defers to the `instructions` field of its own response. Reduces idle catalog token usage, but relies on the LLM calling the skill tool/resource when it needs detail. See "Known limitations" below. |
| `ha_get_dashboard_screenshot` (+ `include_screenshot` on `ha_config_get_dashboard`, `return_screenshot` on `ha_config_set_dashboard`) | `enable_dashboard_screenshot` (dev app); or web Settings UI master + sub-toggle; or `ENABLE_BETA_FEATURES=true` + `HAMCP_ENABLE_DASHBOARD_SCREENSHOT=true` env vars | Render one or more responsive Lovelace images so the AI can see what it reads or creates. Rendering runs in a separate, opt-in engine (Puppet or WPE Screenshot Engine) that you install yourself. Nothing heavy is installed unless you enable this AND install an engine. |

## How to enable

The steps depend on how you run ha-mcp:

### Dev channel app (Home Assistant users)

The dev channel app still shows its beta sub-flags on its
Configuration page. Toggle them there and restart the app. The app
turns the master beta toggle on for dev app users at start-up, so no
web-UI step is needed.

### Stable channel app (Home Assistant users)

The stable app does NOT show individual beta toggles. Use the web
Settings UI instead:

1. Open the app's web UI tab.
2. Open the **Server Settings** tab.
3. Flip **Enable beta features** on.
4. Enable the desired beta toggle below it (e.g. **Enable YAML config
   editing (beta)**).
5. Restart the app.

### Non-add-on installs (Docker, uvx, pip)

Either flip the master + sub-toggles in the web Settings UI as above, or
set both env vars: `ENABLE_BETA_FEATURES=true` AND the specific sub-flag
env var (e.g. `ENABLE_YAML_CONFIG_EDITING=true`). ha-mcp ignores a
sub-flag env var unless the master is also true.

## Known limitations

### `ha_config_set_yaml`

This tool edits `configuration.yaml` and package files directly and bypasses Home Assistant's config-entry flow. It has safeguards (backup before every edit, YAML validation, key allowlist, path traversal blocking, post-edit config check), but operators should know the following:

**Two-step confirm flow (on by default).** Because a YAML edit re-serializes the whole file, an edit can change lines the AI never intended to touch (issue #1720). To show that before it reaches disk, the confirm flow is **on by default**. The first `ha_config_set_yaml` call writes *nothing*. It returns `preview: true`, a `confirm_token`, and a unified `diff` of exactly what would change on disk. The AI checks that diff for collateral changes, then repeats the identical call with `confirm_token` added to apply the edit. Every applied write also returns the final `diff`. If the file changed between preview and confirm, the token no longer matches. The tool then re-previews (`confirm_token_mismatch: true`) with a fresh token instead of writing stale content. To turn it off (single-call writes, one less round-trip), use the **Require confirmation for YAML edits** sub-toggle under YAML config editing in the web Settings UI, the dev app Configuration tab, or `ENABLE_YAML_EDIT_CONFIRM=false`.

**Config check has blind spots.** Before an `add` or `replace` is written, the edited key's whole value goes through its integration's own validation (the config validator, `CONFIG_SCHEMA` or platform schemas Core runs at start-up). If that validation raises an error, the tool does not write the configuration. Some integrations (template, automation, script) log an invalid entry and skip it instead of raising. Such an entry is written, and the reload's `reload_log` or the post-edit check's `config_check_invalid_items` reports it. The tool writes the following and leaves them to the post-edit check: content Core cannot load yet (a `!secret` not in secrets.yaml, a missing include), an integration or platform that is not installed or whose requirements do not install, and theme files. HA's config check runs automatically after each edit, and you can run it manually via `ha_get_system_health(include=["config_check"])`. It validates YAML syntax but does not catch all integration-level schema errors. The post-edit check reports Core's errors and, as `config_check: "warnings"`, its warnings and the automations and scripts Core loads as unavailable entities, with their validation errors. The manual check also returns Core's `warnings`, which leave the result `valid`. An edit can pass validation and HA can boot cleanly, yet the target entity silently does not exist. Common LLM mistakes include mixing legacy and modern template sensor syntax, wrong field names (`value_template:` vs `state:`), and bad Jinja expressions.

**Package files must be ones Home Assistant loads.** The tool refuses a write to a file under a folder that no `homeassistant: packages: !include_dir_*named` binds, because Home Assistant would never read it. The exception is a file that is itself a package (`<name>: !include packages/<file>`). A file in a `packages/` folder nothing binds is also writable while configuration.yaml does not load, or while it holds no keys (blank, comments only, or `{}`) and a package is an empty mapping (an inline `{}` or an included file with no keys). Inside a bound folder, the tool also refuses a file the loader skips: one whose name, or a folder above it, starts with `.`, and, with `!include_dir_named`, one whose name is not a valid package name (a slug: `_lights.yaml` and `My Lights.yaml` are not). `!include_dir_merge_named` takes the package names from the keys, so the tool does not check the file name there.

**`action: remove` removes the entire top-level key.** If you ask an LLM to remove a single sensor, it can delete the entire `template:` key, not just the intended entry.

**Many keys require a full HA restart.** A write runs the reloads Home Assistant has for it: `<key>.reload`, and `<platform>.reload` for every `platform` the edit writes or drops whose integration has a platform for that key (a `sensor:` entry with `platform: template` reloads `template`). A reload service exists only once its integration is loaded (by an earlier YAML block or by anything else that set it up). A key whose integration is not loaded yet, and a key with no reload service, need a restart. The tool response's `post_action` says which happened. After a reload, `repair_issues` lists the repairs Home Assistant shows for the key's integration or one of those platforms (an ignored one with `ignored: true`). `reload_log` lists the warnings and errors its log recorded during the reload. So the answer also shows a configuration that Home Assistant refuses only when the integration sets up.

**`command_line:` entries execute shell commands.** The allowlist includes `command_line:` for legitimate use cases, but an LLM could inadvertently create a sensor with a command that reads sensitive files or modifies the system.

**The key allowlist is extensible per install.** Some integrations are YAML-first by design and too install-specific to hardcode globally. **Extra YAML write keys** (the "HA-MCP File & YAML Tools" integration options, the web Settings UI nested under YAML config editing, or `HA_MCP_EXTRA_YAML_KEYS`) takes a comma-separated list of extra top-level keys `ha_config_set_yaml` may write on this install, e.g. `alert2`. The tool combines the integration-options set and the server setting, so a key configured in either place takes effect. Everything else stays the same: the file allowlist, the confirm flow, the backup, and the post-edit config check all still apply. An extra key with no reload service gets the conservative full-restart path. A small set of keys can never be added to this setting, because they redefine Home Assistant's own trust boundary, not one integration's config: `homeassistant:` (auth providers, and the `packages:` root that bounds this very surface), `http:` (trusted proxies, CORS, IP-ban), `frontend:` and `lovelace:` (both load JavaScript modules into the authenticated dashboard). The tool keeps refusing those with an explicit message. This limit covers the per-key edit path; `action="replace_file"` rewrites a whole file and has never been key-validated.

**Recovery requires filesystem access.** If an edit causes HA to enter recovery mode (e.g., a bad `!include` reference), `ha_config_set_yaml` cannot fix its own damage, because the custom component doesn't load in recovery mode. Recovery requires SSH, the File Editor app, or `docker exec`.

**Per-edit backups are restorable via `ha_manage_backup`.** List, view, restore, and delete them with `ha_manage_backup(scope="edits", ...)`; the list names the folder that holds them (`backup_dir`), which the embedded server keeps at `.ha_mcp/backups/` in the Home Assistant config directory. Full HA snapshot tarballs are separate: create, list, and restore them with `scope="snapshot"`.

**Recommended prerequisites:**
- Comfort with editing `configuration.yaml` via SSH or File Editor when things go wrong
- Understanding that you should prefer dedicated tools (`ha_config_set_helper`, `ha_config_set_automation`, `ha_config_set_script`, etc.) for anything they support

### `ha_list_files`, `ha_read_file`, `ha_write_file`, `ha_delete_file`

These tools give direct access to your Home Assistant filesystem. They require `HAMCP_ENABLE_FILESYSTEM_TOOLS=true` and the `ha_mcp_tools` custom component, installed and active. Install the component through the Marketplace (default catalog entry `homeassistant-ai/ha-mcp`); an AI agent can drive that install with the generic store tools (`ha_get_hacs_info`, `ha_manage_hacs`).

**Access is restricted but sensitive.** The built-in writable directories are `www/`, `themes/`, `custom_templates/`, and `dashboards/`; `ha_read_file` additionally allows reading config YAML files, logs, and `custom_components/`. Power users can grant further read+write access to extra config-relative files and directories or the HAOS sibling volumes (`/share`, `/media`, and `/ssl`, which is read-only on HAOS and Supervised) via the web Settings UI. Each is opt-in, and the `ha_mcp_tools` component enforces it. An AI assistant with these tools enabled has meaningful read and write access to your HA configuration.

**Limited undo.** `ha_delete_file` and `ha_write_file` (with `overwrite=True` or `edits`) change existing files. They require auto-backup and snapshot a text file first, restorable with `ha_manage_backup(scope='edits')`. With the auto-backup throttle above 0, a change inside that window takes no new snapshot, so restoring the file's last snapshot also removes the changes made since it. Binary files cannot be captured. A snapshot keeps CRLF line endings as stored. There is no recycle bin.

**Policy rules and `edits`.** A security policy rule that matches `overwrite` or `content` in a call's arguments does not match an `edits` call. In a block list, such a call therefore runs without approval; to require approval, add a condition on `args.edits` with the *is present* operator. In an allow list, such a call still needs approval, and that same condition would let every `edits` call run without one.

**Requires the custom component.** If `ha_mcp_tools` is not installed and active, all file tools return an error with installation instructions.

### `ha_manage_custom_tool`

This tool gives the AI a sandboxed Python interpreter (`pydantic-monty`) as an escape hatch for operations no built-in tool covers. The AI can also save tools for reuse via `save_as` / `run_saved` / `list_saved`, and delete them from inside the sandbox via `delete_saved_tool(name)`. Sandbox code can call the HA REST API directly (`api_get`/`api_post`), send HA WebSocket commands (`ws_send`), or call other registered MCP tools (`call_tool`). The sandbox blocks filesystem and arbitrary network I/O, but operators should still know the following:

**The AI gets to write and run code on your HA instance.** The sandbox keeps code away from the filesystem and the public network. Code can still call any tool the MCP server has registered, including write/destructive tools, and any endpoint reachable via the HA REST or WebSocket API. The WebSocket surface alone covers most registry CRUD (areas, devices, entities, automations) and template rendering. So in effect this means "do whatever HA's own UI can do, in any combination." Treat it as a generic "do whatever existing tools allow you to do, in any combination" capability, not a tightly scoped per-feature tool.

**Saved tools persist by default in the dev app and the in-process server.** Tools the AI saves via `save_as` go to `CODE_MODE_SAVED_TOOLS_PATH` (defaults to `/data/saved_tools.json` in the app) and load again on the next start. The cap is 256 saved tools per instance. For a clean slate, stop the app and delete the file. To migrate between environments, copy that JSON file to the new instance. It survives app updates, but **not** app uninstall/reinstall (the `/data` volume is recreated). The integration's in-process server keeps them in `.ha_mcp/saved_tools.json` under the Home Assistant config directory. For a clean slate there, note the file shown as **Saved-tools path** in the settings panel (this file unless you changed it), disable the HA-MCP Server entry, delete that file, then enable the entry again (a running server writes its cached tools back on the next save). It has no in-memory-only mode: an empty path falls back to that file. Elsewhere (pip / uvx / Docker direct), persistence is opt-in: set `CODE_MODE_SAVED_TOOLS_PATH=/path/to/tools.json` to enable.

**A saved tool that calls `ha_call_service`, `ha_manage_pipeline` or `ha_call_assist` with `llm_api` needs the strict-mode key too.** While strict best-practices mode is on (the default), `call_tool` returns `{"error": ...}` for a gated tool without the key, and a saved tool that ignores the result still reports success. The key changes every hour, so it cannot be stored in the tool. Check your saved tools, and untick the tool they call under **Strict best-practices mode** on the settings page to let them run without it.

**Recursive self-call is blocked, but composition is not.** The sandbox refuses to call `ha_manage_custom_tool` from inside itself, so it can't recurse directly. It can still chain every other tool the server registers. A buggy or adversarial prompt can still cause unexpected fan-out across destructive tools.

**Resource limits are best-effort.** 30s wall-clock, 10 MB memory, recursion depth 100, and 100 API/tool calls per execution are enforced by the sandbox runtime; the per-execution call cap is enforced by ha-mcp itself. All four are configurable via the `CODE_MODE_MAX_*` env vars within the bounds defined in `src/ha_mcp/config_settings.py`. They protect against runaway loops, not against intentionally crafted abuse. Keep `ENABLE_CODE_MODE=false` in any environment where untrusted prompts can reach the server.

**Outbound HTTP is restricted to your HA instance.** `api_get` / `api_post` reject absolute URLs (`http://...`, `https://...`), protocol-relative URLs (`//host/...`), and userinfo (`user@host/...`). This stops a prompt-injected LLM from sending the request elsewhere and leaking the HA bearer token in the still-attached `Authorization` header. Only HA-relative paths reach the underlying httpx client.

**Safer-path enforcement on REST and WebSocket.** Several endpoints have wrapping MCP tools that run validation, lint, hash-locking, or invariant checks. Raw `api_post` / `ws_send` would skip those checks. The sandbox blocks a small denylist on each surface:

- `api_post`: writes to `/api/states/<entity_id>` (which can conjure ghost entities), `/api/events/<HA-internal-event-name>` (Core internal events that can fan out into user automations), `/api/config/{automation,script,scene}/config/*` (forced through `ha_config_set_automation` / `ha_config_set_script` / `ha_config_set_scene`), and service calls to the `ha_mcp_tools` domain. These match the decoded path (`%73tates/...` is `states/...`), and an endpoint whose path has a `.` or `..` segment is refused outright.
- `ws_send`: `config/core/update` (rewrites HA's location/timezone/currency in `.storage/core.config`; `ha_call_service`'s `ws_command` sends it) and the commands in `BLOCKED_WS_WRITE_COMMANDS` (`src/ha_mcp/tools/util_helpers.py`), which names the tool to use for each and which `ws_command` refuses too: dashboard and resource writes (`lovelace/config/save`, `lovelace/dashboards/*`, `lovelace/resources/*`, `ha_mcp_tools/dashboard_edit`, `ha_mcp_tools/dashboard_view_edit`; forced through `ha_config_set_dashboard` / `ha_config_set_dashboard_resource`), automation, script and scene writes through `ha_mcp_tools/config_editor` (forced through their own config tools), and area, device, entity, floor, label and category registry writes, deletions included (forced through `ha_set_area_or_floor` / `ha_set_device` / `ha_set_entity` / `ha_remove_entity` etc.). Both surfaces also refuse credential, user and host SSH-key management by policy (`raw_ws_refusal` in the same file): `auth/*` except `auth/current_user`, `config/auth/*`, `config/auth_provider/*`, and `supervisor/api` calls to Supervisor's `/auth` endpoints or `/os/ssh/authorized_keys`, with or without the `/v2` prefix. `auth/long_lived_access_token` would return a new long-lived token in plain text. Both refuse `matter/remove_matter_fabric` too: it unpairs a Matter device from a controller and cannot be undone. `ws_command` refuses every `ha_mcp_tools/*` command. `ws_send` refuses `ha_mcp_tools/server_entry_update` (older components register it, and there it installs any pip requirement as the server), `ha_mcp_tools/oauth_callbacks_update` (the admin-only OAuth callback allowlist) and a `call_service` frame for the `ha_mcp_tools` domain, and keeps the component's read commands, its `call_service` / `call_event` bridges, which refuse that domain themselves, and `ha_mcp_tools/llm_tool_call` and `ha_mcp_tools/core_tools`, which run any other tool of an LLM API, writes included, and themselves refuse the LLM API tools that manage users, sessions and tokens. In those two frames and in an `execute_script` frame, `ws_send` also refuses an `ha_mcp_tools` service and an action the backup controls hold, and in an `execute_script` frame a templated action name.
- Service calls to other domains (`POST /api/services/<domain>/<service>`), webhook firing (`POST /api/webhook/<id>`), custom event types (`POST /api/events/my_event_name`), and registry **read** queries (e.g. `config/area_registry/list`) all stay allowed.

**The denylists are not a boundary.** They stop Code Mode's raw bridges from sending the refused calls directly; other routes reach the same things. Code Mode is a deliberately broad and dangerous tool, and no further frame or route is closed one by one. A script saved with `call_tool("ha_config_set_script", ...)` and then run can call the `ha_mcp_tools` file services, `get_caller_token` included, and keeps the token in its trace. The component's `ha_mcp_tools/call_action` bridge runs a backup action whatever Backup Read Only and the snapshot settings say, so the backup controls do not limit Code Mode either. `api_post` can drive any config entry's options flow, the HA-MCP server entry's Configure form included, which sets the OAuth callback allowlist. It can also open an HA-MCP settings panel session and change this server's settings through it. So the File & YAML Tools permissions and the server's own settings do not limit what Code Mode can do. Use it only in sessions you are watching, never unattended, and keep it off where untrusted prompts can reach the server.

**Sandbox failures are classified.** When sandboxed code raises, the error response uses one of three codes, with suggestions for that category: `SANDBOX_LIMIT_EXCEEDED` (memory / time / recursion / invocation cap), `SANDBOX_SYNTAX_UNSUPPORTED` (imports, classes, `with`, `match`, hard syntax errors) or `SANDBOX_RUNTIME_ERROR` (everything else). Previously every Monty failure showed up as `INTERNAL_ERROR` with "check the Python code for syntax errors" advice. That advice misled callers when the real cause was a memory cap or a missing module import.

**Sandbox actions are auditable.** Every state-changing sandbox call (`POST /api/...`, every `ws_send`) logs a structured `sandbox.api_post` / `sandbox.ws_send` line at DEBUG level. Blocked attempts (e.g. a refused `POST /api/states/...` or a refused `config/core/update`) log a `sandbox.api_post.blocked` / `sandbox.ws_send.blocked` line at INFO level, so they show in default operator logs.

For a full forensic trail of allowed calls, log at DEBUG. In the app and on a standalone server, set `LOG_LEVEL` (**Server Settings → Diagnostics → Log level**) to DEBUG and restart the server; a standalone server in OAuth or OIDC mode reads only the environment variable. The in-process server logs through Home Assistant: raise the logger of its `tools_code` module with HA's [`logger:` integration](https://www.home-assistant.io/integrations/logger/) in **`configuration.yaml`**:

```yaml
# configuration.yaml
logger:
  default: warning
  logs:
    custom_components.ha_mcp_tools._bundled.ha_mcp.tools.tools_code: debug
```

Reload the `Logger` integration (or restart HA) to apply.

**ARM platforms require the async sandbox path.** On systems where `Monty.run_async` is unavailable, the tool fails fast with a clear error instead of falling back silently.

**Recommended prerequisites:**
- You're comfortable with the AI authoring small Python snippets that wrap existing tools or HA REST endpoints
- You have `destructiveHint=True` confirmation enabled on the MCP client and you actually read the prompts

### `enable_lite_docstrings`

Replaces the docstrings on 15 heavy ha-mcp tools (`ha_config_get_automation`, `ha_config_set_automation`, `ha_config_get_script`, `ha_config_set_script`, `ha_config_get_scene`, `ha_config_set_scene`, `ha_config_list_helpers`, `ha_config_set_helper`, `ha_config_get_dashboard`, `ha_config_set_dashboard`, `ha_call_service`, `ha_config_set_yaml`, `ha_search`, `ha_manage_backup`, `ha_report_issue`) with shorter variants that defer schema and example detail to `ha_get_skill_guide` (or its `skill://` resource), except `ha_report_issue`, which defers to the `instructions` field of its own response. This is a behaviour flag, not a new tool.

Both lists above are checked against `_LITE_DOCSTRINGS` by `test_documented_tool_lists_cover_every_mapped_tool`, so a tool added to the mapping without a docs update fails CI instead of drifting silently.

**Where the deferred detail lives.** Each mapped tool declares its destination in `_LITE_DOCSTRING_DESTINATIONS` (`LITE_DOCSTRING_DESTINATIONS` in `src/ha_mcp/server_tool_text.py`), in one of three forms, each with a matching test:

| Destination | Meaning | Enforced by |
|---|---|---|
| `references/<file>.md`, `SKILL.md` | A file in the bundled skill pack. The lite text carries a `ha_get_skill_guide` pointer to reach it. | `test_every_lite_destination_resolves` reads the file out of the **vendored** pack, so a description cannot defer to guide content that is not shipped. |
| `tool-response:<field>` | The guidance ships in the tool's own response. Used by `ha_report_issue`, because issue reporting is ha-mcp product meta and the skill pack's CONTRIBUTING forbids coupling skill content to specific MCP tool names. | The field must actually be returned, and the lite text must name it. |
| `self-contained` | The entry defers nothing: the trimmed text carries everything it needs. **No entry uses this today**. It gives a tool the skill pack does not cover an honest option, instead of pointing at content that isn't there. | The lite text must carry **no** `ha_get_skill_guide` pointer and name no reference file, so an entry cannot quietly start advertising content the pinned submodule does not contain. |

There is no exemption list: every entry is checked against the form it declares.

**The trade-off.** This reduces idle tool-catalog token usage, but relies on the LLM calling the skill tool (or reading the skill resource) when it needs detail. Some models skip the extra tool call and produce worse output than they would with the full docstrings.

**Search discoverability shrinks too.** Clients that BM25-search the tool catalog (claude.ai's native deferred-tool search, ha-mcp's own `enable_tool_search` index) see fewer tokens per lite-mapped tool. Natural-language queries that matched words in the full docstring may rank lower or miss. ha-mcp's explicit `_SEARCH_KEYWORDS` boosts still apply on top of the lite text, but coverage outside those boosts is thinner.

To reduce these effects, pair this toggle with one of the following:

- A client that supports MCP resources (the model can read `skill://` directly without an extra tool round-trip).
- `enable_tool_search`: the search transform's description already points the LLM to the skill resources.
- A clear system prompt that tells the LLM to consult `ha_get_skill_guide` before creating/editing automations, scripts, or helpers.

**Startup warning.** When you enable this flag via environment variable, ha-mcp logs a single WARNING line at startup, so users without the app see the trade-off in their logs. The app UI shows the same warning in the toggle's description.

**What is replaced.** Only the descriptions in the MCP `list_tools` reply change. The Python docstrings in `src/ha_mcp/tools/` stay the same: a FastMCP transform installed during server initialisation does the substitution. Tools not in the lite mapping pass through with their original descriptions.

**Recommended prerequisites:**
- A client that lets you watch tool-call traces, so you can see whether the LLM fetches the skill content before acting
- Willingness to disable the flag if the model regresses on your prompts

### Dashboard screenshot (`ha_get_dashboard_screenshot` / `include_screenshot` / `return_screenshot`)

Rendering does not run inside ha-mcp; it runs in a separate screenshot-engine
app. ha-mcp supports balloob's **Puppet** app (headless Chromium) and the
**WPE Screenshot Engine** app. ha-mcp does not vendor either; you install an
engine yourself. On HA OS / Supervised, leaving the engine URL blank enables
Supervisor discovery after the app is installed and started. Discovery checks
the app's slug, name, and option schema before connecting. If more than one
supported engine is running, set `HAMCP_DASHBOARD_SCREENSHOT_ENGINE_URL` to
choose one. Operators should know:

**Setup by deployment.**
- *HA OS / Supervised:* install and start either **Puppet** from
  `https://github.com/balloob/home-assistant-addons` or **WPE Screenshot
  Engine** from `https://github.com/Nischay-Pro/ha-wpe-screenshot-engine`.
  Add the selected repository under Settings > Apps > Install app > ⋮ >
  Repositories (Settings > Add-ons > Add-on store before Home Assistant
  2026.2). Configure the engine's Home Assistant token as described below.
  The assistant can add the repository and install/start the selected app via
  `ha_manage_app`; you still need to provide its token in the app options.
  Puppet is discovered at its internal port 10000; WPE Screenshot Engine is
  discovered at its internal port 8080. The WPE app's default host port is
  19433 for clients outside the shared app network.
- *Docker / Container:* run either screenshot engine as a sidecar and set
  `HAMCP_DASHBOARD_SCREENSHOT_ENGINE_URL` to the URL reachable from ha-mcp.
  Puppet listens on port 10000; WPE Screenshot Engine listens on port 8080
  inside its container.
- *stdio / standalone:* not supported (no place to host the engine); the tool
  returns a clear error.

**A Home Assistant long-lived access token is required.** Puppet uses its
`access_token` option; WPE Screenshot Engine uses `home_assistant_token`.
There is no token-less mode: the app's Supervisor token is not a valid HA
frontend credential (HA Core rejects it), and a token cannot be minted
programmatically. Create the token under Profile > Security, ideally for a
dedicated, low-privilege user, because the engine holds whatever access that
token grants. If the token is missing or invalid, the engine cannot render the
authenticated dashboard and ha-mcp reports a screenshot failure.

Puppet dispatches Home Assistant's `settheme` event on cold renders. Home
Assistant saves the theme on the frontend profile of the user whose token the
engine runs with, and syncs it to that user's real web and mobile sessions. This
flips that user's whole UI (#1909). Since Puppet 2.6.1 a screenshot that
requests neither a theme nor dark mode no longer writes
(balloob/home-assistant-addons#89); one that requests either still does, and
an older Puppet writes on every render.

The screenshot and dashboard-get tools **detect** this and report it, but
never write: they read the engine account's saved theme before and after the
render and, when it changed, emit a warning naming the previous value. To undo
it, make a separate, explicitly write-annotated call:
`ha_manage_theme(action="set_engine_theme", value=..., expected_current=...)`.
Pass both values from the warning, so a theme changed in the meantime is
refused instead of overwritten. This keeps these tools
honestly `readOnlyHint: True` (#1991). `ha_manage_theme(action=
"get_engine_theme")` inspects the same value. This is the engine
account's *per-user* profile, a different layer from the backend default that
`action="set"` changes.

WPE Screenshot Engine applies requested theme, dark-mode, and language
preferences temporarily in its browser. It suppresses Home Assistant's
frontend user-data writes for theme and language, then restores browser
storage, so these request options do not change the saved profile. The theme
warning and restore workflow above address Puppet's behavior.

**For Puppet, give the engine its own Home Assistant user and long-lived
token** and the profile change lands on an account nobody looks at, so no real
session is disturbed. ha-mcp still emits the warning, because it has no
signal that an account is dedicated, but you can safely ignore it. Language
selection is local to Puppet's browser session.

To change the Puppet engine app's own options (such as `keep_browser_open`)
or to restart it, use `ha_manage_app`; the screenshot tools only render and
never modify the engine app's configuration.

**Both engines' HTTP listeners have no inbound authentication.** Anyone who
can reach an engine can request fully-authenticated dashboard renders. Puppet
uses port 10000; WPE Screenshot Engine listens on internal port 8080 and
publishes host port 19433 by default. Keep the engine on a trusted network and
do NOT expose its listener to an untrusted LAN or the internet. Puppet's
upstream app describes itself as a prototype with "no security."

**Charts are best-effort.** Canvas cards (ApexCharts, mini-graph-card,
history-graph) paint after the dashboard reports "loaded". The default
render-settle is generous, but a heavy chart card may still come back blank.
For those, raise `wait_ms` on the standalone `ha_get_dashboard_screenshot` tool.

**Prefer stable view addressing.** The standalone tool accepts
`url_path` plus the view's configured `views[].path`; dashboard get
responses expose `render_paths` for every static view. The legacy raw
`dashboard_path` remains supported, but a numeric route such as `lovelace/0`
returns a warning when that view has a stable named path. Strategy dashboards
generate views at runtime, so they expose only their dashboard base route.

**Responsive and deterministic requests.** The standalone
`ha_get_dashboard_screenshot` tool accepts the full width, height, zoom, wait,
orientation, theme, dark-mode, language, image-format, and render-timeout
controls; the dashboard get/set workflows expose only `include_screenshot` /
`return_screenshot` plus `view_path` and render at defaults. `viewport_presets`
(standalone only) renders an ordered batch using `mobile` (390x844), `tablet`
(768x1024), and `desktop` (1280x800); every image is returned as a native MCP
image block. Both engines support PNG, JPEG, WebP, and BMP, each with its
matching MIME type, but client/model support for less-common image formats
varies.

Raw image responses stream under server safety limits of 20 MiB per image and
40 MiB per batch, before MCP base64 encoding. Oversize responses use the
distinct `IMAGE_PAYLOAD_TOO_LARGE` error class. If one viewport in a batch
fails after another succeeded, the response keeps the successful native image
blocks.
The standalone tool reports `partial=true`; dashboard get/set workflows report
`screenshot_partial=true`; both include ordered `screenshot_failures` entries
identifying the failed preset and failure class. The call errors only when every
requested viewport fails.

The structured `screenshots` metadata binds each image to its `content_index`,
render path, viewport, engine request, local capture options, byte length, MIME
type, and SHA-256 digest. Neither engine reports whether Home Assistant accepted
or fell back from a requested theme or language, so ha-mcp explicitly marks
the frontend context as not confirmed.

**Capturing below the fold.** By default the render is clipped to the viewport.
Pass `height="auto"` or the backwards-compatible `full_page=true` to request
content-sized capture. Puppet caps auto-height at 4000 px. WPE Screenshot
Engine uses its configured full-page height limit (default 12000 px,
configurable from 1000 to 12000 px), with a width-dependent effective cap. It
tiles tall documents; vertically scrolling inner containers return an error.
For the backwards-compatible
`full_page=true` alias only, an HTTP 400 from a Supervisor-identified Puppet
app below version 2.5.0 triggers the legacy 4096 px fixed-height retry and
reports `legacy_full_page_fallback=true`. WPE and engines without verified
Puppet version information return the original error; explicit
`height="auto"` remains strict.

**Current engine limits.** Neither engine exposes a device-pixel-ratio control
or returns applied-context metadata to ha-mcp. ha-mcp also cannot observe an
MCP client silently dropping an image after successful server-side
serialization. There is no screenshot file/media fallback: inline native MCP
images remain the only transport, avoiding unauthenticated persisted artifacts.

**Graceful by design, with one deliberate exception.** If the feature is off,
both `include_screenshot` and `return_screenshot` return the dashboard config /
write result with a `warnings` entry. `return_screenshot` (set) also degrades a
render failure to a warning so it never breaks a write that already committed.
`include_screenshot` (get) does not commit a dashboard/config write, and the
screenshot *is* the requested payload, so a total render failure returns
an error (matching the standalone `ha_get_dashboard_screenshot` tool) instead
of a warning a caller might miss. Screenshot operations stay **available** in server Read
Only Mode: both entry points are `readOnlyHint: True`, so the transform does
not hide them and the middleware does not block them (#1991 removed the
exemption that used to block them, pinned by
`test_dashboard_config_screenshot_now_passes`). Puppet renders can still
persist theme/dark preferences on the engine account, and ha-mcp reports that
in warnings. In Read Only Mode you get the warning but cannot act on it,
because `ha_manage_theme` is exempted only for its read actions
(`get_engine_theme` inspects the value; `set_engine_theme` stays blocked).

**Raw rendered paths remain constrained.** `ha_get_dashboard_screenshot`
validates legacy `dashboard_path` values (rejects URLs, query strings,
fragments, `..`, and backslashes) and checks the first route segment against
Home Assistant's registered Lovelace dashboards. A raw path therefore cannot
use the engine's independent credential to render another frontend panel.
