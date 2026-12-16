# Developer Mode

Developer mode registers one hidden MCP tool, `ha_dev_manage_mcp_server`, intended
for people developing or testing ha-mcp itself. It is **off by default**, and
while it is off the tool is never registered — MCP clients cannot see or call it.

> **Warning**: with developer mode on, any connected MCP client (i.e. any AI
> agent using this server) can change server settings and restart the server.
> Enable it only on instances used for development/testing.

## Enabling

The toggle lives at the **very bottom of the web settings UI**: Server
Settings tab → **Developer** section (below the beta features). Flip the
switch, confirm the warning, and restart the server for the tool to
register. Alternatively set the `HAMCP_ENABLE_DEV_MODE=true` env var.

The flag is intentionally absent from the app (add-on) Configuration page.

Rewriting tool security policies and deciding queued approvals needs a second
toggle in the same section — see [Security policy access](#security-policy-access).

## Actions

| Action | What it does |
| ------ | ------------- |
| `info` | Reports the server and Home Assistant versions, deployment mode, Python version and data directory, and the `ha_mcp_tools` component's server entry when there is one (`component_server_entry`): its ID and its `role`, which says whether that entry is this server or a separate one. Warns when the component cannot be read. |
| `restart` | Restarts this server: config-entry reload in embedded mode, Supervisor self-restart in app (add-on) mode. Standalone processes must be restarted externally. |
| `list_pending` | Lists the tool calls currently blocked on a tool-security-policy approval, with each one's token, arguments, and expiry. Reports an empty list when policies were off at startup (no approval queue exists). |
| `approve` / `deny` | Decides one blocked call by `token`. Requires [security policy access](#security-policy-access). |
| `list` | Returns what the settings page reads: its feature flags (`features`) and advanced settings (`advanced`), each value with its origin: `env` (pinned, read-only), `file` (override file), `addon` (Supervisor-managed), or `default`. |
| `set` | Saves one setting the way the settings page does, with the same checks and the same error. |
| `reset` | Removes one setting's override-file entry, returning it to its default. Refused for env-pinned settings, like `set`, and for settings managed by the app (add-on), which `set` saves as app options. |
| `list_tools` | Returns what the Tools tab reads, plus each tool's security gate (`gated`). A tool missing from `states` is enabled; one with `disabled_by` exists only after that setting is on and the server has restarted. |
| `set_tool` | Changes one tool's `state`, `llm_api` exposure, and/or its security `gate` (`gated=`). All requested changes are validated before anything is written. `tool='*'` is refused — author wildcard rules through `set_policy`. `gated=` requires [security policy access](#security-policy-access). Under an allow list (`rule_effect: "allow"`) the unconditional rule approves the tool, so `gated=true` removes it and `gated=false` adds it. |
| `get_policy` | Returns the full tool-security policy (`rule_effect`, `wait_seconds`, `approval_ttl_minutes`, `event_decisions_enabled`, `rules`, `version`, `schema_version`) plus whether the policy engine is enabled and live. |
| `set_policy` | Writes the full policy, schema-validated and guarded by the `version` from your last `get_policy` (optimistic concurrency). The whole document is replaced, so a field you leave out reverts to its default — omitting `event_decisions_enabled` switches off approving from Home Assistant events, and the response warns when a write does that. Omitting `rule_effect` while the stored policy is an allow list is refused, because the default would invert it. Requires [security policy access](#security-policy-access). |
| `get_backup_config` | Returns the auto-backup config fields (the Backups tab's settings), with each value's origin. |
| `set_backup_config` | Changes auto-backup settings, routed through the Supervisor in app (add-on) mode and the override file elsewhere. |
| `export_settings` / `import_settings` | Moves the settings between HA-MCP installations, like the settings page's own export and import. |

Changes persist immediately but — like the web UI — most settings only take
effect after a `restart`. Security gates, policy edits, and LLM-API exposure
apply live.

On a [fork dev environment](dev-ha-env.md), push a commit to the run's switch ref to rebuild the embedded server and restart Home Assistant. To exercise the Marketplace install or update, use the snapshot branch instructions in the same guide.

## Security policy access

The dev tool can rewrite the very policies that gate the agent calling it:
`set_policy` replaces the policy wholesale, `set_tool` with `gated=` adds or
removes a per-tool approval gate, and `approve` / `deny` decide queued
approvals — and because a gated call's error carries its approval token, an
agent could otherwise accept its own blocked calls.

That access is a **separate toggle, off by default**:
`dev_tools_security_policy_access` (`HAMCP_DEV_SECURITY_POLICY_ACCESS`), in
the same **Developer** section of the web settings UI, directly below the
dev-mode switch. Developer mode can stay on with policy access off.

While it is off, these are refused with `AUTH_INSUFFICIENT_PERMISSIONS`:

- `set_policy`
- `set_tool` with `gated=` (a `state` / `llm_api`-only call still works, and a
  combined `state` + `gated` call is refused whole, before the state change is
  written)
- `approve` and `deny`
- `set` / `reset` of `enable_tool_security_policies` — turning the engine off
  would bypass every gate at once on the next restart (and the dev tool can
  restart the server)

Reads stay available either way: `get_policy`, `list_tools`, `list_pending`,
and `list` are never gated. `list` marks the guarded settings honestly:
`enable_tool_security_policies` reports `editable: false` with
`locked_reason: policy_access_required` while access is off, and
`dev_tools_security_policy_access`, `enable_security_policy_tool` and
`custom_instructions` report `editable: false` with
`locked_reason: web_ui_or_env_only`. An env-pinned row keeps its plain env
story instead — the pin is the lock an operator must lift first.

`dev_tools_security_policy_access` applies **live** — no restart needed —
while `enable_security_policy_tool` takes effect on the next restart. The dev
tool never writes either, nor `custom_instructions`: `set` and `reset` of all
three are refused even while access is on. Flipping
`enable_security_policy_tool` registers `ha_manage_security_policy` (which can
rewrite the policies) once the server restarts, the same end state as
unbuckling the leash, and `custom_instructions` is the text that steers every
connected agent. Change them in the web settings UI or via the env vars.

This is a leash on the dev tool's settings actions, **not a sandbox**.
Developer mode can restart the server, and `ha_manage_app` can change other
apps, including the HA-MCP app from a server that runs outside it.
`read_only_mode` likewise stays writable by the dev tool **by design** —
developer mode is expected to be able to lift it. Where that boundary matters,
gate those tools with policy rules — or keep dev mode off; it remains a
trusted-operator feature.
