> **Breaking change (v7.3.0):** `ha_config_set_yaml` has been moved to [beta](docs/beta.md).

<div align="center">
  <img src="https://raw.githubusercontent.com/homeassistant-ai/ha-mcp/master/docs/img/ha-mcp-logo.png" alt="Home Assistant MCP Server Logo" width="300"/>

  # HA-MCP — Manage Home Assistant with AI

  <!-- mcp-name: io.github.homeassistant-ai/ha-mcp -->

  <p align="center">
    <img src="https://img.shields.io/badge/tools-85-blue" alt="85 Tools">
    <a href="https://github.com/homeassistant-ai/ha-mcp/releases"><img src="https://img.shields.io/github/v/release/homeassistant-ai/ha-mcp" alt="Release"></a>
    <a href="https://github.com/homeassistant-ai/ha-mcp/actions/workflows/e2e-tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/homeassistant-ai/ha-mcp/e2e-tests.yml?branch=master&label=E2E%20Tests" alt="E2E Tests"></a>
    <a href="LICENSE"><img src="https://img.shields.io/github/license/homeassistant-ai/ha-mcp.svg" alt="License"></a>
    <br>
    <a href="https://github.com/homeassistant-ai/ha-mcp/commits/master"><img src="https://img.shields.io/github/commit-activity/m/homeassistant-ai/ha-mcp.svg" alt="Activity"></a>
    <a href="https://github.com/jlowin/fastmcp"><img src="https://img.shields.io/badge/Built%20with-FastMCP-purple" alt="Built with FastMCP"></a>
    <img src="https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fhomeassistant-ai%2Fha-mcp%2Fmaster%2Fpyproject.toml" alt="Python Version">
    <a href="https://github.com/sponsors/julienld"><img src="https://img.shields.io/badge/GitHub_Sponsors-☕-blueviolet" alt="GitHub Sponsors"></a>
    <a href="https://homeassistant-ai.github.io/ha-mcp/"><img src="https://img.shields.io/badge/Website-docs-teal" alt="Website"></a>
  </p>

  <p align="center">
    <em>Configure and automate Home Assistant with Claude, ChatGPT, and other AI assistants.</em>
  </p>
</div>

---

![Demo with Claude Desktop](https://raw.githubusercontent.com/homeassistant-ai/ha-mcp/master/docs/img/demo.webp)

---

## 🚀 Get Started

The recommended way to run ha-mcp is the **HA-MCP integration**. It installs into Home Assistant through the built-in Marketplace, runs the full server **in-process**, and works on **every** Home Assistant installation type — Home Assistant OS, Supervised, Container, and Core — with full feature parity. It is the easiest setup in every case: setup asks for an administrator access token and how clients may connect.

**Add it to Home Assistant via the Marketplace (the preferred install):**

[![Open HA-MCP in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=homeassistant-ai&repository=ha-mcp&category=integration)

**Quick start:**

> HA-MCP requires Home Assistant Core 2026.12.1 or newer. Of the versions that meet it, the current stable release is supported, and the next beta while one is out.

1. Install the **HA-MCP integration** (requires **Home Assistant 2026.12.1 or newer**; see [compatibility details](docs/in-process-server.md#requirements)).
   Open **Settings → Marketplace**, accept its first-run warning, and search for **HA-MCP**, then **Install**. HA-MCP is in the default catalog, so installing it and receiving its updates do not require connecting GitHub or adding a custom repository. The badge above also opens its catalog page.
   Already installed from the earlier `homeassistant-ai/ha-mcp-integration` repository? It keeps receiving the same releases. Keep GitHub connected in the Marketplace for its background checks on that custom repository.
   Older installed releases may still appear as **HA-MCP Custom Component**; searching for **HA-MCP** matches both names.
2. **Restart Home Assistant.**
3. Decide which administrator account the server acts as. Either create a long-lived access token on your own account (your profile → **Security** → **Long-lived access tokens** → **Create token**; it works from anywhere if it leaks, and the server's changes show under your name), or, safer, create an account just for HA-MCP under **Settings → People → Add person** with **Allow login**, **Local access only** and **Administrator** on. Never use your own login for the second option.
4. Go to **Settings → Devices & Services → Add Integration**, search for **HA-MCP** and choose **HA-MCP Server**. Paste your token, or enter the user name and password of the account you made for HA-MCP (HA-MCP creates its token), pick how clients may connect — **Remote access through Home Assistant** (start with **Secret URL**, the simplest; **Home Assistant sign-in** adds a login) and/or **Network access: Local network** — then click **Submit**. Both start disabled, so a client on another device needs one of them.
5. Copy the connect URL from the entry's **Configure** screen (**Settings → Devices & Services → “HA-MCP — Manage Home Assistant with AI” → HA-MCP Server → Configure**). A notification confirms the server started and points you there.
6. Paste that URL into your AI client — done.

**Connect URL.** The Configure screen gives you a Home Assistant webhook URL for remote clients — `https://<your-ha-domain>/api/webhook/<webhook-id>` through Nabu Casa or any reverse proxy already pointed at Home Assistant (locally, `http://<ha-host>:8123/api/webhook/<webhook-id>`). For clients on the same network, the server is also reachable directly at `http://<ha-ip>:9584/private_<random>`.

- **Replaces other install methods:** the in-process server is a complete, standalone ha-mcp install — it takes the place of the app (add-on), Docker, and standalone Python and Local stdio methods. Run only one; do not run the in-process server alongside another install.
- **Local only?** Leave remote access disabled at setup (or turn off **Remote access via webhook** in the entry options) — no webhook is registered at all, while the direct port and sidebar panel keep working.
- **Settings panel:** while the server runs, an admin-only **HA-MCP** panel appears in the Home Assistant sidebar for managing tools, feature flags, backups, and themes. You can export and import your settings there to [move between the mirror and catalog installations](docs/FAQ.md#do-i-need-to-move-from-homeassistant-aiha-mcp-integration-to-the-catalog-listing) or [from the app, Docker or a standalone server](docs/FAQ.md#can-i-move-my-settings-between-the-app-docker-standalone-and-the-in-process-server).
- **Optional authentication:** set **Authentication mode** to `ha_auth` to require a Home Assistant account sign-in instead of using the secret URL as the credential.
- **Manual install (no Marketplace):** copy `custom_components/ha_mcp_tools/` from this repository into your Home Assistant `config/custom_components/` directory, then restart and add the integration as above.

The component's second entry type, the **File & YAML services entry** (**HA-MCP File & YAML Tools**), is only needed if you enable ha-mcp's opt-in file and YAML editing tools (feature flags, off by default) — skip it otherwise; you can add it later at any time. It works with any server type (in-process, app, Docker, or stdio).

[Full in-process server documentation →](docs/in-process-server.md) · [Setup Wizard for client-specific config →](https://homeassistant-ai.github.io/ha-mcp/setup/)

### 🏠 Home Assistant app (add-on)

Prefer to run ha-mcp as a Home Assistant **app (add-on)**? On **Home Assistant OS** and **Supervised** installs it is a close second — no access token to manage, and it works with Claude Desktop, Claude.ai, ChatGPT, and any other MCP client on your local network or configured for remote access.

1. Add the repository to your Home Assistant instance:

   [![Add Repository](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fhomeassistant-ai%2Fha-mcp)

   If that opens the App store without an add-repository dialog (a [known Home Assistant issue](https://github.com/home-assistant/my.home-assistant.io/issues/698)), add it manually: **Settings → Apps → Install app → ⋮ → Repositories**, then paste `https://github.com/homeassistant-ai/ha-mcp`.

2. Install **"Home Assistant MCP Server"** from **Settings → Apps → Install app** and click **Start**.
3. Open the **Logs** tab to find your unique MCP URL.
4. Connect your AI client to that URL — **no token or credential setup needed**.

[Full app documentation →](homeassistant-addon/DOCS.md)

> ⚠️ **Supported setups**
>
> - **One server per Home Assistant.** The component's in-process server entry, the app, and the Docker and PyPI HTTP servers are independent ways to run the same server. Running two against one instance is not supported; the component's File & YAML Tools entry next to an external server is fine. Keeping two entries for the same server in one client (for example a local `uvx --python 3.14 ha-mcp@latest` entry alongside an app or component URL) is a known cause of connection hangs.
> - **No per-client Home Assistant access.** ha-mcp has no accounts of its own: clients that share one server share its Home Assistant access, even when a remote-access sign-in decides who may connect. [OAuth mode](docs/OAUTH.md) (`ha-mcp-oauth`) lets each user enter their own Home Assistant token instead; it runs on the standalone Docker/PyPI server only and is an advanced beta feature, not recommended for regular use.
> - **Concurrent writes.** Several clients writing at once, and parallel calls to the same write tool, are not officially supported, even where the server allows them. `ha_tool_concurrency` (`HA_TOOL_CONCURRENCY`) caps Home Assistant tool calls across the whole server; it cannot tell clients apart and does not make simultaneous edits safe.

### Other install methods

Most installations should use the HA-MCP integration or the app above. These standalone servers run outside Home Assistant, for advanced setups such as a separate host or a server you manage yourself. The [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) generates the exact client-specific config for each.

Running the server on the same machine as your AI client? Unless another machine needs to connect, bind it to that machine: `MCP_HOST=127.0.0.1` for uvx/pip, or `-p 127.0.0.1:8086:8086` for Docker. See [SECURITY.md](SECURITY.md#local-network-is-the-trusted-zone-for-standard-mode).

- **Docker (HTTP server):** run `ghcr.io/homeassistant-ai/ha-mcp` in HTTP mode, pointed at your Home Assistant URL and a long-lived token (an administrator's is recommended; non-admin tokens work with limitations), and connect your client to its secret URL. See the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) for the full command and per-client config.
- **PyPI / uvx (HTTP server):** run the published `ha-mcp` package with `uvx --python 3.14 --from ha-mcp@latest ha-mcp-web` (or run `ha-mcp-web` after installing with pip) as a streamable-HTTP server the same way. Details in the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/).
- **Local stdio (deprecated and unsupported):** the AI client launches HA-MCP directly. Existing users can [migrate their settings](https://homeassistant-ai.github.io/ha-mcp/setup/#migrate-local-stdio) to the integration (recommended) or to a standalone server.
- **OIDC authentication:** gate remote access behind an external identity provider (Authentik, Keycloak, Auth0, etc.) instead of a secret URL — all authenticated users share the server's Home Assistant credentials. See [OIDC Mode](docs/oidc.md).

### Server configuration

| Setting | Default | Description |
|---------|---------|-------------|
| `HAMCP_INSTANCE_IDENTIFIER` | empty | Optional digit `0`-`9`. When set, exposed tool names change from `ha_<name>` to `ha<digit>_<name>` (for example `ha0_get_overview`) so several Home Assistant instances can stay connected. `PINNED_TOOLS`, `DISABLED_TOOLS`, and saved tool settings use the canonical `ha_*` names. An exposed `ha<digit>_*` name is accepted and stored as that canonical name. Also editable in the web settings UI. Restart required. |

<details>
<summary><b>🌐 Remote access (Nabu Casa / Webhook Proxy app / OpenAI Tunnel)</b></summary>

> **Using the HA-MCP custom component?** You do not need the **Webhook Proxy** — the component has its own built-in webhook for remote access (see the **Get Started** quick start at the top). The proxy is for the **app** (it can also front another external server via its `mcp_server_url` option). The **OpenAI Tunnel** below is different: it applies to **any** install method when Home Assistant isn't publicly reachable at all (no Nabu Casa or reverse proxy).

Already have **Nabu Casa** or another reverse proxy pointing at your Home Assistant? The Webhook Proxy app routes MCP traffic through your existing setup — no separate tunnel or port forwarding needed.

1. Install the **MCP Server app** (see above) and the **Webhook Proxy** app from the same store
2. Start the webhook proxy and **restart Home Assistant** when prompted
3. Copy the webhook URL from the app logs:
   ```
   MCP Server URL (remote): https://xxxxx.ui.nabu.casa/api/webhook/mcp_xxxxxxxx
   ```
4. Configure your AI client with that URL

For other remote access methods (Cloudflare Tunnel, custom reverse proxy), see the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/).

**ChatGPT / Codex behind a firewall (OpenAI Tunnel).** ChatGPT connectors normally require a publicly reachable URL. If you can't (or don't want to) expose one, the community [OpenAI Tunnel for HA-MCP](https://github.com/norpol/hass-codex-tunnel-mcp) integration by [@norpol](https://github.com/norpol) runs OpenAI's [`tunnel-client`](https://github.com/openai/tunnel-client) inside Home Assistant and connects your local MCP server URL to an OpenAI-hosted tunnel over an outbound-only connection — no port forwarding, reverse proxy, or public URL. Point it at your ha-mcp URL, then attach the ChatGPT connector to the same tunnel ID. See the [FAQ entry](https://homeassistant-ai.github.io/ha-mcp/faq/#openai-tunnel) and [#1811](https://github.com/homeassistant-ai/ha-mcp/issues/1811).

[Webhook proxy documentation →](https://github.com/homeassistant-ai/ha-mcp/blob/master/homeassistant-addon-webhook-proxy/DOCS.md)

</details>

### 🧙 Setup Wizard for 15+ clients

**Claude Code, Gemini CLI, ChatGPT, Open WebUI, VSCode, Cursor, and more.**

<p>
<a href="https://homeassistant-ai.github.io/ha-mcp/setup/"><img src="https://img.shields.io/badge/Open_Setup_Wizard-4A90D9?style=for-the-badge" alt="Open Setup Wizard" height="40"></a>
</p>

Having issues? Check the **[FAQ & Troubleshooting](https://homeassistant-ai.github.io/ha-mcp/faq/)**

---

## 💬 What Can You Do With It?

Just talk to Claude naturally. Here are some real examples:

| You Say | What Happens |
|---------|--------------|
| *"Create an automation that turns on the porch light at sunset"* | Creates the automation with proper triggers and actions |
| *"Add a weather card to my dashboard"* | Updates your Lovelace dashboard with the new card |
| *"The motion sensor automation isn't working, debug it"* | Analyzes execution traces, identifies the issue, suggests fixes |
| *"Make my morning routine automation also turn on the coffee maker"* | Reads the existing automation, adds the new action, updates it |
| *"Create a script that sets movie mode: dim lights, close blinds, turn on TV"* | Creates a reusable script with the sequence of actions |

Spend less time configuring, more time enjoying your smart home.

---

## ✨ Features

| Category | Capabilities |
|----------|--------------|
| **🔍 Search** | Fuzzy entity search, deep config search, system overview |
| **🏠 Control** | Any service, bulk device control, real-time states |
| **🔧 Manage** | Automations, scripts, helpers, [dashboards](docs/dashboard-edits.md), areas, zones, groups, calendars, blueprints |
| **📊 Monitor** | History, statistics, camera snapshots and image entities, automation traces, ZHA devices |
| **💾 System** | Backup/restore, updates, apps, device registry |
| **🔒 Safety** | Read Only Mode toggle, per-tool enable/disable, tool security policies (user approval), automatic edit backups |

Template helper edit backups capture persisted options through the HA-MCP custom component, using either its Server entry or File & YAML Tools entry. Helper edits, generic integration options edits, and deletion capture the stable config-entry identity and entity ID/name mapping. Capture refuses degraded secret scrubbing. Restoring an existing helper requires a fresh safety backup, removes optional settings absent from the snapshot, and verifies persisted options.

For Template backup listing and bulk deletion, filter by the config-entry ID returned as `entity_id` by capture. Capture accepts an entity alias; the history filters use the stable config-entry ID. Recreation reports its replacement config-entry ID and saved entity mapping separately.

If the original entry has been deleted, restore recreates the helper and reports its new config-entry ID. The saved entity ID and custom name are restored when available; an occupied entity ID is refused before creation. Older snapshots without entity metadata cannot preserve renamed entity IDs. If a collision or verification failure occurs after creation, the new helper and source backup are retained and the result reports the new entry for inspection. Other entity/device registry settings are not restored. Helper and integration edits through the same server wait until restore finishes; other Home Assistant clients are outside this coordination. Failed or uncertain restores report their outcome and safe refusal reasons; inspect the current helper before retrying.

<details>
<!-- TOOLS_TABLE_START -->

<summary><b>Complete Tool List (85 tools)</b></summary>

| Category | Tools |
|----------|-------|
| **Apps (add-ons)** | `ha_get_app`, `ha_manage_app` |
| **Areas & Floors** | `ha_list_floors_areas`, `ha_remove_area_or_floor`, `ha_set_area_or_floor` |
| **Assist** | `ha_manage_pipeline` |
| **Automations** | `ha_config_get_automation`, `ha_config_remove_automation`, `ha_config_set_automation` |
| **Blueprints** | `ha_manage_blueprints` |
| **Calendar** | `ha_config_get_calendar_events`, `ha_config_remove_calendar_event`, `ha_config_set_calendar_event` |
| **Camera** | `ha_get_camera_image` |
| **Dashboard** | `ha_get_dashboard_screenshot` *(beta)* |
| **Dashboards** | `ha_config_delete_dashboard_resource`, `ha_config_delete_dashboard`, `ha_config_get_dashboard`, `ha_config_list_dashboard_resources`, `ha_config_set_dashboard_resource`, `ha_config_set_dashboard` |
| **Developer** | `ha_dev_manage_mcp_server` |
| **Device Registry** | `ha_get_device`, `ha_remove_device`, `ha_set_device` |
| **Energy** | `ha_manage_energy_prefs` |
| **Entity Registry** | `ha_get_entity`, `ha_remove_entity`, `ha_set_entity` |
| **Files** | `ha_delete_file` *(beta)*, `ha_list_files` *(beta)*, `ha_read_file` *(beta)*, `ha_write_file` *(beta)* |
| **Groups** | `ha_config_list_groups`, `ha_config_remove_group`, `ha_config_set_group` |
| **HACS** | `ha_get_hacs_info`, `ha_manage_hacs` |
| **Helper Entities** | `ha_config_list_helpers`, `ha_config_set_helper`, `ha_remove_helpers_integrations` |
| **History & Statistics** | `ha_get_automation_traces`, `ha_get_history`, `ha_get_logs`, `ha_manage_logs` |
| **Integrations** | `ha_get_integration`, `ha_get_system_health`, `ha_set_integration` |
| **Labels & Categories** | `ha_config_get_category`, `ha_config_get_label`, `ha_config_remove_category`, `ha_config_remove_label`, `ha_config_set_category`, `ha_config_set_label` |
| **Matter** | `ha_manage_radio` |
| **Scenes** | `ha_config_get_scene`, `ha_config_remove_scene`, `ha_config_set_scene` |
| **Scripts** | `ha_config_get_script`, `ha_config_remove_script`, `ha_config_set_script` |
| **Search & Discovery** | `ha_get_overview`, `ha_get_state`, `ha_search` |
| **Service & Device Control** | `ha_call_assist`, `ha_call_event`, `ha_call_service`, `ha_list_services` |
| **System** | `ha_config_get_yaml` *(beta)*, `ha_config_set_yaml` *(beta)*, `ha_manage_backup`, `ha_manage_custom_tool` *(beta)*, `ha_manage_security_policy`, `ha_manage_theme`, `ha_manage_updates`, `ha_reload_core`, `ha_restart` |
| **Todo Lists** | `ha_get_todo`, `ha_remove_todo_item`, `ha_set_todo_item` |
| **Utilities** | `ha_eval_template`, `ha_report_issue` |
| **Zones** | `ha_get_zone`, `ha_remove_zone`, `ha_set_zone` |

<!-- TOOLS_TABLE_END -->
</details>

When calling a service with `ha_call_service`, pass its domain and service name
separately, for example `domain="light"` and `service="turn_on"`. Use the exact
lowercase names returned by `ha_list_services`, including any hyphens.

Strict best-practices mode, on by default, blocks `ha_call_service`,
`ha_manage_pipeline` and the config write tools until the agent reads
`ha_get_skill_guide` and passes the key it finds there as `BestPracticeKey`. The
settings page lists these tools under **Strict best-practices mode**; untick one
to use it without the key.

Use `ha_get_system_health(include=["zha_network"])` for signal readings or
`include=["zha_network_full"]` for complete device records. With `ha_mcp_tools`,
the ZHA, Z-Wave (`zwave_network`) and Matter (`matter_network`) sections show
the first enabled, non-ignored config entry as Home Assistant lists it, and read
the radio only while that entry is loaded. An entry that is not loaded comes
back with Home Assistant's state and reason. A home without such an entry
(including a Zigbee2MQTT-only setup) gets an empty section. Without the
component, the sections read Home Assistant's WebSocket API directly, and the
ZHA section says that its entry is not checked.

Z-Wave configuration values can be read through `ha_manage_radio` with
`command="zwave_js/get_config_parameters"` or
`command="zwave_js/get_raw_config_parameter"`, even when their configuration
entities are disabled or absent. The first reads the Z-Wave JS cache; the
second asks the device for one full root parameter.
See [parameter reads, freshness, and examples](docs/zwave-parameter-reads.md).

---

## 🆚 ha-mcp vs. Home Assistant's built-in MCP Server

Home Assistant ships its own [MCP Server integration](https://www.home-assistant.io/integrations/mcp_server/). It is built on the **Assist** pipeline, so a connected MCP client can read and control the entities you have exposed to Assist and run the intents Assist understands — handy for voice-style control of already-exposed devices.

ha-mcp is a standalone server built for **configuring, building, and debugging** your smart home, not just controlling it. On top of device control, it adds capabilities the built-in integration does not have:

| Capability | Built-in MCP Server | ha-mcp |
|------------|:-------------------:|:------:|
| Control exposed devices, query states | Yes | Yes |
| Entity scope | Only entities exposed to Assist | Everything in Home Assistant |
| Create / edit automations, scripts, scenes | No | Yes |
| Build & edit dashboards | No | Yes |
| Debug automations from traces, read history & logs | No | Yes |
| Manage helpers, areas, zones, labels, groups | No | Yes |
| Backups, apps, Marketplace, device & entity registry | No | Yes |

**Rule of thumb:** Use the built-in integration for voice-style control of devices you have already exposed; use ha-mcp when you want an AI assistant that can also build and maintain your Home Assistant setup.

---

## 🔌 Custom Component (ha_mcp_tools) — File & YAML Services

The **HA-MCP integration** also powers a set of privileged tools that standard Home Assistant APIs can't provide: file system access and YAML config editing. (The same component runs the full server in-process — that's the recommended install in the **Get Started** section at the top.) Its **File & YAML services entry** (**HA-MCP File & YAML Tools**) enables the tools below.

If an external server says the component is starting after a Home Assistant restart, try again within 60 seconds. If it reports a component of another version, update the integration in the Marketplace. See [component compatibility](docs/agents/custom-component.md#compatibility) for details.

**Tools that require the component:**

| Tool | Description |
|------|-------------|
| `ha_config_set_yaml` *(beta)* | Safely add, replace, or remove top-level YAML keys in `configuration.yaml` and package files (automatic backup, validation, and config check) |
| `ha_list_files` *(beta)* | List files in allowed directories |
| `ha_read_file` *(beta)* | Read files from allowed paths (config YAML, logs, and allowed directories) |
| `ha_write_file` *(beta)* | Write files to allowed directories |
| `ha_delete_file` *(beta)* | Delete files from allowed directories |

`ha_call_assist` and template helper edit backups and restores also require the component, using either its Server entry or File & YAML Tools entry. These tools return an error with installation instructions if the component is missing.

When the server runs as the HA-MCP app, `ha_manage_app` reaches another app's web UI through Ingress only with the component: Supervisor opens Ingress sessions for Home Assistant, not for apps. Without it, the call returns the installation hint; an app's own exposed port (`port`) still works.

A server that runs outside Home Assistant (the app, Docker or pip) needs the component of its own release for these tools. After a server update, update HA-MCP in the Marketplace and restart Home Assistant; until then they return an error that says so. The in-process server always runs the release its component ships with.

These tools also require beta feature flags. See **[Beta Features](docs/beta.md)** for how to enable them — including the `ENABLE_BETA_FEATURES` master flag, which must be on before the filesystem/YAML sub-flags take effect.

### Install

Install the **HA-MCP File & YAML Tools** entry from the same **HA-MCP integration**:

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=homeassistant-ai&repository=ha-mcp&category=integration)

Requires **Home Assistant 2026.12.1 or newer**; see [compatibility details](docs/in-process-server.md#requirements) for manual installs. Open **Marketplace**, accept the first-run warning, search for **HA-MCP**, and **Install**. The main repository is in the default catalog. Or copy `custom_components/ha_mcp_tools/` from this repository into your HA `config/custom_components/` directory.

After installing, restart Home Assistant, then open **Settings** > **Devices & Services** > **Add Integration**, search for **HA-MCP**, and add the **HA-MCP File & YAML Tools** entry.

To run the full ha-mcp server in-process through this same component, see the **Get Started** section at the top and the [full in-process server documentation →](docs/in-process-server.md).

---

## 🧠 Better Results with Agent Skills

This server gives your AI agent tools to control Home Assistant. For better configurations, pair it with [Home Assistant Agent Skills](https://github.com/homeassistant-ai/skills) — domain knowledge that teaches the agent Home Assistant best practices.

An MCP server can create automations, helpers, and dashboards, but it has no opinion on *how* to structure them. Without domain knowledge, agents tend to over-rely on templates, pick the wrong helper type, or produce automations that are hard to maintain. The skills fill that gap: native constructs over Jinja2 workarounds, correct helper selection, safe refactoring workflows, and proper use of automation modes.

### Bundled Skills (built-in)

Skills from `homeassistant-ai/skills` are bundled and served as [MCP resources](https://modelcontextprotocol.io/docs/concepts/resources) via `skill://` URIs. Any MCP client that supports resources can discover them automatically — no manual installation needed. Clients that support the MCP [Skills extension](https://modelcontextprotocol.io/community/working-groups/skills-over-mcp) (protocol `2026-07-28`) can also list and fetch them with `skills/list` and `skills/get`. For tool-only clients (claude.ai, etc.), the best-practices skill is reachable through the `ha_get_skill_guide` tool: call it with no arguments to read `SKILL.md`, or with `file` set to a path `SKILL.md` links to read that reference file. Resources are not auto-injected into context — clients must explicitly request them, so idle context cost is just the metadata listing.

`ha_get_skill_guide` is a mandatory tool: the catalog always exposes it (it can't be disabled) so tool-only clients never see a silently missing skill surface.

Skills can still be installed manually for clients that prefer local skill files — see the [skills repo](https://github.com/homeassistant-ai/skills) for instructions.

---

## 🔍 Tool Discovery for AI Agents

By default, the full tool catalog (~85 tools) is listed to the client through the standard MCP `tools/list` response. Clients with deferred / on-demand tool loading (claude.ai, Claude Desktop, Claude Code) handle that fine — tools are pulled into context only when needed, so idle context cost is near-zero.

For setups *without* deferred tool support — models like Claude Haiku, Gemini, OpenAI-compatible local models and smaller open-weights models, or clients that inline all tool schemas regardless of model (e.g. GitHub Copilot CLI) — listing the full tool catalog up front adds a lot of idle context and can overwhelm smaller models. To address that, the server ships with a **search-based discovery mode** built on top of FastMCP's BM25 search transform.

### Smaller or local LLMs (Ollama, etc.)

If your model can't see the tools or your Home Assistant, it may be getting handed the whole tool catalog at once and struggling with it. It's recommended to try the following to see if it helps:

- **Enable tool search** (`ENABLE_TOOL_SEARCH=true`, or the app option below). Instead of listing every tool up front, the server defers the catalog behind a search interface so the model pulls in only the tools it needs, when it needs them.
- **Raise the model's context window above the default.** Local runtimes ship with small defaults (Ollama's `num_ctx` is one example) that can't hold a large tool set plus the conversation — increase it well beyond the default.

### Enable search-based discovery

Set ENABLE_TOOL_SEARCH=true (or toggle the option in the HA app). The full catalog is replaced in the tool list with four entry points plus a small set of always-visible "pinned" tools (ha_search, ha_get_overview, ha_report_issue, etc.). All tools remain callable directly by name once discovered:

| Tool | Purpose |
|------|---------|
| `ha_search_tools` | BM25 English-keyword search across all tools, pinned ones included. A hidden tool comes back compact: name, one-line description (the docstring's first paragraph), a one-line `params` list (types, enum values, required) and the proxy that executes it. `ha_search_tools(tools=[...])` returns the full definition (description, input schema and annotations) of the named tools, the second hop before a call. A pinned tool returns a name-only stub (`pinned: true`) pointing back at the tool list, and does not use up a result slot. |
| `ha_call_read_tool` | Execute a `readOnlyHint` tool by name. Safe — clients can auto-approve. |
| `ha_call_write_tool` | Execute a write tool that creates or updates data. |
| `ha_call_delete_tool` | Execute a tool that removes / deletes data. |

The proxy split lets MCP clients apply different permission policies per category (e.g. auto-approve reads, prompt for writes, confirm deletes) without parsing tool docstrings.

A `ha_manage_*` tool combines several operations, so it is reachable from more than one proxy: `ha_call_write_tool` and `ha_call_delete_tool` run the whole tool, while `ha_call_read_tool` runs only the read actions Read Only Mode approves (the same per-call verdict), so a manage tool with no approved read actions is not reachable there. Search results list each proxy the tool can be reached through. In Read Only Mode only `ha_call_read_tool` is listed; the other two still answer a client that holds them in a cached tool list, and any write they carry gets the Read Only Mode error rather than `Unknown tool`.

| Setting | Default | Description |
|---------|---------|-------------|
| `ENABLE_TOOL_SEARCH` | `false` | Replace full tool catalog with search-based discovery (tools deferred behind on-demand search). |
| `TOOL_SEARCH_MAX_RESULTS` | `5` | Max hidden tools returned per `ha_search_tools` call (range 2–10); a pinned tool that ranks inside that top count is added as a name-only stub on top of it. |
| `PINNED_TOOLS` | empty | Comma-separated canonical `ha_*` tool names to keep always visible. The web settings UI is the primary way to manage this. An exposed `ha<digit>_*` name is accepted and stored as the canonical name. |

### When to enable

- **Claude Haiku, OpenAI-compatible local models, Gemini, or any model without native deferred tool support** — large idle-context savings. The same applies to clients that inline all tool schemas regardless of model (e.g. GitHub Copilot CLI, even when running Claude Sonnet/Opus).
- MCP clients that cap total tool count (some cap at 100) — surfaces a minimal set (~10 tools) instead of 85.
- **Cost-sensitive deployments** — fewer idle tokens per turn.

Leave it off in clients with deferred tool loading (claude.ai, Claude Desktop, Claude Code); the full catalog has no idle cost there, direct calls skip the search step, and the client's built-in tool search is the better choice — there is no benefit to running ha-mcp's on top of it. Whether tools are deferred depends on the client and model combination: the same model can behave differently per client — GitHub Copilot CLI running Claude Sonnet/Opus inlines the full catalog and still benefits from tool search here. Some Codex models and ChatGPT include deferred tools too — check your client/model directly to confirm its features so you don't leave this enabled unnecessarily.

> 🔄 **Refresh your client's tool list after changing this (or any) setting.** Toggling `ENABLE_TOOL_SEARCH` (or changing pinned/disabled tools, Read Only Mode, etc.) changes the tools the server exposes, but your AI client keeps serving its **cached** tool list until it re-fetches. Restarting the app or Home Assistant does **not** refresh the client — reconnect or refresh the MCP server in your client (e.g. in ChatGPT open **Settings**, then the plugin settings, select the connector and click **Refresh tools**; disconnect and reconnect a Claude Desktop custom connector; refresh the tools list of a claude.ai connector; or quit and reopen Claude Desktop for a server in `claude_desktop_config.json`), then start a new conversation. If you skip this, newly enabled tools won't appear in the client at all, and tools the server no longer exposes still show as available but fail when called (`Unknown tool`, or the Read Only Mode error for a write tool that mode hides). ChatGPT sometimes keeps serving the stale list even after the connector is removed and re-added under the same name — if tools are still missing after a refresh, delete the connector and create a new one with a **different name**. The [FAQ](https://homeassistant-ai.github.io/ha-mcp/faq/#chatgpt-stale-tools) has the full steps.

For the HA app, the same option is documented in [`homeassistant-addon/DOCS.md`](homeassistant-addon/DOCS.md#enable_tool_search) along with the in-app settings UI for fine-grained tool enable/disable/pin.

### Per-URL tool catalog

`ENABLE_TOOL_SEARCH` defaults to off, and it sets the catalog of the main endpoint only. When several clients share one server, give each the URL for the catalog it needs: a client with built-in tool search keeps the full list, a small-context client gets the search tools. The suffixes are fixed overrides that ignore `ENABLE_TOOL_SEARCH`:

```text
Main endpoint (follows ENABLE_TOOL_SEARCH):  https://example.com/private_your_secret
Always the full catalog:                     https://example.com/private_your_secret/catalog/full
Always the search tools:                     https://example.com/private_your_secret/catalog/search
Read-only, search tools:                     https://example.com/private_your_secret/readonly/catalog/search
```

Each URL keeps its catalog for the life of the connection, so a client picks its catalog only by the URL it is given. Reconnect the client after changing its URL so it refreshes its tool list. Home Assistant webhook URLs accept the same suffixes, alone or after `/readonly`: `https://your-ha.example/api/webhook/<webhook-id>/catalog/search`. This needs an embedded integration or Webhook Proxy app (add-on) release that serves them, with a matching MCP server; an older one returns 404 for a suffixed URL. Stdio runs one client per server process, so set `ENABLE_TOOL_SEARCH` in that client's server environment instead.

---

### Read-only HTTP connections

Append `/readonly` to the server's HTTP MCP endpoint to restrict that connection
to the existing Read Only Mode while other clients keep normal access:

```text
Normal:     https://example.com/private_your_secret
Read-only:  https://example.com/private_your_secret/readonly
```

OAuth and OIDC connections use the same login/provider: for example,
`https://example.com/mcp/readonly`. No additional secret or server is required.
Read-only connections hide write tools and block write calls, including calls
through cached tools or search proxies. The global Read Only Mode setting still
restricts both endpoints when enabled. Reconnect the client after changing its URL
so it refreshes its tool list.

This is a connection mode for automated agents, not a separate permission on the
credential: the same credentials still work at the normal endpoint. Home Assistant
webhook URLs also accept the suffix:
`https://your-ha.example/api/webhook/<webhook-id>/readonly`. This requires the
updated embedded integration or Webhook Proxy dev app (add-on), together with
the updated MCP server.

## 🧪 Dev Channel

Want early access to new features and fixes? Dev releases (`.devN`) are published on every push to master.

**[Dev Channel Documentation](docs/dev-channel.md)** — Instructions for pip/uvx, Docker, and Home Assistant app.

---

## 🤝 Contributing

For development setup, testing instructions, and contribution guidelines, see **[CONTRIBUTING.md](CONTRIBUTING.md)**.

For comprehensive testing documentation, see **[tests/README.md](tests/README.md)**.

---

## 🔒 Privacy

Ha-mcp runs **locally** on your machine. Your smart home data stays on your network.

- **No telemetry today** — anonymous usage stats are a planned future feature (as of June 2026); when it lands it will follow your Home Assistant analytics/telemetry setting (which you can override), announced prominently in the release notes and the web Settings UI at least one month beforehand
- **No personal data collection** — we never collect entity names, configs, or device data
- **User-controlled bug reports** — only sent with your explicit approval

For full details, see our [Privacy Policy](PRIVACY.md).

---

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

---

## 🙏 Acknowledgments

- **[Home Assistant](https://home-assistant.io/)**: Amazing smart home platform (!)
- **[FastMCP](https://github.com/jlowin/fastmcp)**: Excellent MCP server framework
- **[Model Context Protocol](https://modelcontextprotocol.io/)**: Standardized AI-application communication
- **[Claude Code](https://github.com/anthropics/claude-code)**: AI-powered coding assistant
- **[PolicyLayer](https://policylayer.com/)**: Argument-path predicate DSL shape (`args.domain in [...]` with `eq`/`in`/`regex`/`contains`/`exists`/...) inspired the per-tool approval rule schema (#966).

## 👥 Contributors

### Maintainers

- **[@julienld](https://github.com/julienld)** — Project creator.
- **[@sergeykad](https://github.com/sergeykad)** — Core maintainer.
- **[@kingpanther13](https://github.com/kingpanther13)** — Core maintainer.
- **[@Patch76](https://github.com/Patch76)** — Core maintainer.

### Contributors

- **[@bigeric08](https://github.com/bigeric08)** — Explicit `mcp` dependency for protocol version 2025-11-25 support.
- **[@airlabno](https://github.com/airlabno)** — Support for `data` field in schedule time blocks.
- **[@ryphez](https://github.com/ryphez)** — Codex Desktop UI MCP quick setup guide.
- **[@Danm72](https://github.com/Danm72)** — Entity registry tools (`ha_set_entity`, `ha_get_entity`) for managing entity properties.
- **[@Raygooo](https://github.com/Raygooo)** — SOCKS proxy support.
- **[@cj-elevate](https://github.com/cj-elevate)** — Integration & entity management tools (enable/disable/delete); person/zone/tag config store routing.
- **[@maxperron](https://github.com/maxperron)** — Beta testing.
- **[@kingbear2](https://github.com/kingbear2)** — Windows UV setup guide.
- **[@konradwalsh](https://github.com/konradwalsh)** — Financial support via [GitHub Sponsors](https://github.com/sponsors/julienld). Thank you! ☕
- **[@knowald](https://github.com/knowald)** — Area resolution via device registry in `ha_get_system_overview` for entities assigned through their parent device. Financial support via [GitHub Sponsors](https://github.com/sponsors/julienld). Thank you! ☕
- **[@zorrobyte](https://github.com/zorrobyte)** — Per-client WebSocket credentials in OAuth mode, fixing WebSocket tool failures.
- **[@deanbenson](https://github.com/deanbenson)** — Fixed `ha_deep_search` timeout on large Home Assistant instances with many automations.
- **[@saphid](https://github.com/saphid)** — Config entry options flow tools (initial design, #590).
- **[@adraguidev](https://github.com/adraguidev)** — Fix menu-based config entry flows for group helpers (#647).
- **[@transportrefer](https://github.com/transportrefer)** — Integration options inspection (`ha_get_integration` schema support, #689).
- **[@teh-hippo](https://github.com/teh-hippo)** — Fix blueprint import missing save step.
- **[@smenzer](https://github.com/smenzer)** — Documentation fix.
- **[@The-Greg-O](https://github.com/The-Greg-O)** — REST API for config entry deletion.
- **[@restriction](https://github.com/restriction)** — Responsible disclosure: python_transform sandbox missing call target validation.
- **[@lcrostarosa](https://github.com/lcrostarosa)** — Diagnostic and health monitoring tools concept (#675), inspiring system/error logs, repairs, and ZHA radio metrics integration.
- **[@roysha1](https://github.com/roysha1)** — Copilot CLI support in the installation wizard; replaced placeholder logo SVGs with real brand icons on the documentation site.
- **[@teancom](https://github.com/teancom)** — Fix add-on stats endpoint (`/addons/{slug}/stats`).
- **[@TomasDJo](https://github.com/TomasDJo)** — Category support for automations, scripts, and scenes.
- **[@bzelch](https://github.com/bzelch)** — `python_transform` support for automations and scripts.
- **[@gcormier](https://github.com/gcormier)** — Windows installer improvements: removed unused variable and fixed terminal closing after install.
- **[@ekobres](https://github.com/ekobres)** — Feature flags for `HAMCP_ENABLE_FILESYSTEM_TOOLS` and the (since removed) `HAMCP_ENABLE_CUSTOM_COMPONENT_INTEGRATION` in the app config, with beta tagging in source and docs.
- **[@w3z315](https://github.com/w3z315)** — Financial support via [GitHub Sponsors](https://github.com/sponsors/julienld). Thank you! ☕
- **[@griffinmartin](https://github.com/griffinmartin)** — Added OpenCode (by Anomaly) as a selectable AI client in the setup wizard, with both stdio and streamable HTTP support.
- **[@hhopke](https://github.com/hhopke)** — Fixed app (add-on) API calls to route through HA Core ingress proxy instead of direct container connections, fixing `ha_manage_addon` (now `ha_manage_app`) proxy mode on app installs.
- **[@tomwilkie](https://github.com/tomwilkie)** — JMESPath middleware exploration (#1147) whose review-time token-measurement data informed the design of #1199 and #1225.
- **[@SealKan](https://github.com/SealKan)** — `fields=`/`attribute_keys=` projection on six read-heavy tools (#1225), `ha_call_event` tool (#1239), dashboards-list helper refactor (#1207), `for:`-field duration-math detector in the best-practice checker (#1264), persistent DCR OAuth client registrations across restarts (#1265), and issue-triage prompt token-budgeting (#1522).
- **[@KarelTestSpecial](https://github.com/KarelTestSpecial)** — Cached YAML instance to prevent CPU spikes during bulk edits (#1371).
- **[@corgan2222](https://github.com/corgan2222)** — HA brand assets for custom integration (#1317).
- **[@drseanwing](https://github.com/drseanwing)** — Progress emission via FastMCP `Context` in long-running tools (#1124); tool-discovery / categorized-search docs (#1123).
- **[@fnordpig](https://github.com/fnordpig)** — Config subentry support (#1393) and Assist pipeline management tool (#1392).
- **[@paul43210](https://github.com/paul43210)** — `array_patch` mode in `ha_manage_app` for atomic GET-modify-POST (#1063).
- **[@L1AD](https://github.com/L1AD)** — Filed #966 proposing tool security policies; pointed to PolicyLayer's MCP-security work as prior art that inspired the predicate DSL shape.
- **[@nightcityblade](https://github.com/nightcityblade)** — Updated stale Home Assistant Advanced Mode references after HA 2026.6 made formerly advanced options available by default (#1533).
- **[@emmelutzer](https://github.com/emmelutzer)** — Financial support via [GitHub Sponsors](https://github.com/sponsors/julienld). Thank you! ☕
- **[@pkkr](https://github.com/pkkr)** — `ha_knx_get_project` tool exposing KNX group addresses from an uploaded ETS project file.
- **[@cbowns](https://github.com/cbowns)** — Fixed inconsistent hyphen in setup.astro Codex CLI docs.
- **[@Shaan-alpha](https://github.com/Shaan-alpha)** — Extended `ha_restart` known-good error patterns to cover 502/503 responses from reverse proxies.
- **[@rebelancap](https://github.com/rebelancap)** — Fixed UTC-to-local timezone conversion in `add_timezone_metadata`.
- **[@avienor](https://github.com/avienor)** — Fixed blueprint import E2E test to use local URL instead of host-to-container networking.
- **[@jasonjhofmann](https://github.com/jasonjhofmann)** — Recurring calendar events via `rrule` support in `ha_config_set_calendar_event`.
- **[@vpciii](https://github.com/vpciii)** — Coerce JSON-encoded strings on dict/list tool params.
- **[@pburtchaell](https://github.com/pburtchaell)** — Financial support via [GitHub Sponsors](https://github.com/sponsors/julienld). Thank you! ☕
- **[@norpol](https://github.com/norpol)** — Built the [OpenAI Tunnel for HA-MCP](https://github.com/norpol/hass-codex-tunnel-mcp) companion integration, connecting ChatGPT to a firewalled Home Assistant MCP server (#1811).
- **[@JohnBarton27](https://github.com/JohnBarton27)** — Added the Linux installer and setup guide.
- **[@kbuck1](https://github.com/kbuck1)** — Clarified helper state restoration and the filesystem and YAML settings.
- **[@loganrosen](https://github.com/loganrosen)** — Fixed nested helper options and upgrades from older embedded server versions.
- **[@ghhamcp](https://github.com/ghhamcp)** — Automated Codex review requests for pull requests.
- **[@FWSpider](https://github.com/FWSpider)** — Added an optional `/healthz` endpoint for uptime monitoring.
- **[@SHAREN](https://github.com/SHAREN)** — Added settings UI localization, Russian translations and checks for translated tool placeholders.
- **[@shbatm](https://github.com/shbatm)** — Added external OpenID Connect authentication for standalone deployments.
- **[@nofuturekid](https://github.com/nofuturekid)** — Excluded inactive repair issues from `ha_get_overview`.
- **[@whoamiTM](https://github.com/whoamiTM)** — Included a sample error when deep search fails to fetch individual items.
- **[@Sanjays2402](https://github.com/Sanjays2402)** — Fixed overlapping results across overview pages.
- **[@partymola](https://github.com/partymola)** — Documented the authentication package in the architecture overview.
- **[@C3H3-AI](https://github.com/C3H3-AI)** — Added Simplified Chinese translations for the settings UI.
- **[@cyphercodes](https://github.com/cyphercodes)** — Preserved defaults in required sections of integration setup forms.
- **[@Locodice67](https://github.com/Locodice67)** — Added French translations.
- **[@crs2007](https://github.com/crs2007)** — Added structured error log summaries and kept release notes within GitHub’s size limit.
- **[@cnotin](https://github.com/cnotin)** — Added area ID validation to `ha_set_entity`.
- **[@jeter-1](https://github.com/jeter-1)** — Fixed updates to existing dashboards with hyphenless URLs and added child device area support.
- **[@LINEdev-ipc](https://github.com/LINEdev-ipc)** — Added support for reconfiguring existing integrations through Home Assistant’s own setup flow.
- **[@swissmo](https://github.com/swissmo)** — Added group membership and floor filters to search, bulk selectors and faster feedback for unavailable targets.
- **[@hyeok-yoo](https://github.com/hyeok-yoo)** — Added Korean translations.
- **[@Elioooon](https://github.com/Elioooon)** — Limited Supervisor log fetch times, reduced tool metadata and improved private key redaction.
- **[@grinco](https://github.com/grinco)** — Added concise tool descriptions for `ha_manage_backup` and `ha_report_issue`.
- **[@justadityaraj](https://github.com/justadityaraj)** — Fixed custom sizing for dashboard screenshots.
- **[@vishalhabib99](https://github.com/vishalhabib99)** — Documented missing `ha_call_service` parameters.
- **[@MasterDevwi](https://github.com/MasterDevwi)** — Added concurrency limits and history query safeguards, and reduced work for partial overview requests.
- **[@JasonPeng99](https://github.com/JasonPeng99)** — Added Traditional Chinese translations.
- **[@ItsColby](https://github.com/ItsColby)** — Added backup and restore support for Template helper options.
- **[@harbinresearcher](https://github.com/harbinresearcher)** — Consolidated pytest configuration in `pyproject.toml`.
- **[@davidcoulson](https://github.com/davidcoulson)** — Added the `check_updates` action to refresh the Home Assistant app store.
- **[@tarzan77cz](https://github.com/tarzan77cz)** — Added support for assigning labels to areas.
- **[@jamalkamaladdin](https://github.com/jamalkamaladdin)** — Added Azerbaijani translations.
- **[@Tethys0](https://github.com/Tethys0)** — Added support for enabling and disabling automations at runtime.
- **[@lzyruc](https://github.com/lzyruc)** — Prevented unintended password autofill and validated direct access paths and webhook IDs.
- **[@rmaher001](https://github.com/rmaher001)** — Limited oversized system log entries in compact responses.
- **[@ziptbm](https://github.com/ziptbm)** — Added Z-Wave parameter reads for devices without configuration entities.
- **[@matiasmacera](https://github.com/matiasmacera)** — Added object key matching to tool security policies.
- **[@joshstewart](https://github.com/joshstewart)** — Preserved the caller’s context in service calls from the integration.
- **[@plevart](https://github.com/plevart)** — Added snapshot size and retrieval time to camera image results.
- **[@akshatshahh](https://github.com/akshatshahh)** — Made automation and script validation errors explain how to correct the request.
- **[@levoniust](https://github.com/levoniust)** — Fixed false dashboard validation warnings for `custom:button-card` styles.
- **[@MatScheifi](https://github.com/MatScheifi)** — Added the `custom_instructions` setting for server owners.
- **[@Mattheinrichs](https://github.com/Mattheinrichs)** — Used native Home Assistant data for logs, services and traces, preserved YAML `!input` tags and improved container tests.
- **[@jpav88](https://github.com/jpav88)** — Added safe mode restarts and blocked embedded restarts during database upgrades.
- **[@zfz2005](https://github.com/zfz2005)** — Made backup diffs show changes to the final newline.
- **[@janvt](https://github.com/janvt)** — Fixed visibility checks for hidden scripts, scenes and automations, and aligned pending approval cards.
- **[@Nischay-Pro](https://github.com/Nischay-Pro)** — Added discovery of the WPE Screenshot Engine for dashboard screenshots.
- **[@zollak](https://github.com/zollak)** — Restricted usage log permissions and blocked raw WebSocket commands that manage users or credentials.
- **[@bulldoguk](https://github.com/bulldoguk)** — Removed the unavailable `/backup` directory from the embedded file tools’ root choices.
- **[@felldo](https://github.com/felldo)** — Added exact search and replace for stored text files and inline dashboard resources.
- **[@jlapenna](https://github.com/jlapenna)** — Added separate endpoint URLs for full and searchable tool catalogs.
- **[@Apeksha9389](https://github.com/Apeksha9389)** — Switched webhook proxy liveness tests to real Home Assistant Core.
- **[@viwe-monai](https://github.com/viwe-monai)** — Fixed the README license badge link.
- **[@cpmarexel2f](https://github.com/cpmarexel2f)** — Added Serbian translations in Cyrillic and Latin scripts.
- **[@FenjuFu](https://github.com/FenjuFu)** — Clarified how to leave missing translations for the automatic sync.
- **[@benjamin-m-holden](https://github.com/benjamin-m-holden)** — Fixed time filtering for Supervisor and system service logs.
- **[@Totopo27](https://github.com/Totopo27)** — Migrated server credential tests to real Home Assistant Core.
- **[@cpruijsen](https://github.com/cpruijsen)** — Built `ha_get_system_health` on Home Assistant’s health, repair and configuration data.
- **[@xunguangzlj-cloud](https://github.com/xunguangzlj-cloud)** — Fixed edit backups for long identifiers by limiting filename length.
- **[@cyberthreed](https://github.com/cyberthreed)** — Added support for `image.*` entities to `ha_get_camera_image`.
- **[@rwlove](https://github.com/rwlove)** — Marked the static tool catalog as publicly cacheable.
- **[@Edenglish92](https://github.com/Edenglish92)** — Added shortcuts to settings tabs, individual approvals and the pending approvals list.
- **[@Bsector](https://github.com/Bsector)** — Added Brazilian Portuguese translations.
- **[@A1phaCat](https://github.com/A1phaCat)** — Added a read-only mode switch for the embedded server.
- **[@Burakceliks](https://github.com/Burakceliks)** — Added Turkish translations.
- **[@daswass](https://github.com/daswass)** — Added a hash-only option for reading automation configurations.
- **[@GitDakky](https://github.com/GitDakky)** — Fixed tools rejecting `BestPracticeKey` when the key does not apply.
- **[@rril](https://github.com/rril)** — Added Hebrew translations.
- **[@SeLavi7](https://github.com/SeLavi7)** — Made long argument lists in pending approvals scrollable and accessible.
- **[@AbsSadhu](https://github.com/AbsSadhu)** — Split backup adapters into dedicated modules and unified WebSocket error mapping.
- **[@lumpen-mya](https://github.com/lumpen-mya)** — Excluded templated targets from automation reference lookups.
- **[@moamen-ui](https://github.com/moamen-ui)** — Added Arabic translations.
- **[@mariomaz87](https://github.com/mariomaz87)** — Financial support via [GitHub Sponsors](https://github.com/sponsors/julienld). Thank you! ☕
- **[@shloksangwan](https://github.com/shloksangwan)** — Fixed blocking-call warnings when Home Assistant shuts down.
- **[@ukanuk](https://github.com/ukanuk)** — Added an optional instance digit in tool names to tell multiple Home Assistant servers apart.
- **[@Goldloli](https://github.com/Goldloli)** — Fitted the settings page to phone screens and showed full tool summaries.
- **[@balloob](https://github.com/balloob)** — Stopped the Renovate workflow from running on forks (#2991).
- **[@JoAdo07](https://github.com/JoAdo07)** — Original work on folding `ha_bulk_control` into `ha_call_service` (#3430).
- **[@Space-Venom](https://github.com/Space-Venom)** — Fixed OAuth sign-in behind reverse proxies that block unencoded callback URLs (#2318).
- **[@Tipo-4ek](https://github.com/Tipo-4ek)** — Original work on consolidating the HACS tools (#1045).
- **[@bharat](https://github.com/bharat)** — Responsible disclosures: `python_transform` sandbox hardening (#1462), unauthenticated access to app settings routes and to YAML backups under `www/`.
- **[@lavkumarv](https://github.com/lavkumarv)** — Responsible disclosure: `python_transform` sandbox hardening (#1462).
---

## 💬 Community

- **[GitHub Discussions](https://github.com/homeassistant-ai/ha-mcp/discussions)** — Ask questions, share ideas
- **[Issue Tracker](https://github.com/homeassistant-ai/ha-mcp/issues)** — Report bugs, request features, or suggest tool behavior improvements. Bug reports need the report the `ha_report_issue` tool generates, or a reason why there is none; without either they are closed after 24 hours.

---

## Star History

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://homeassistant-ai.github.io/ha-mcp/star-history/dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="https://homeassistant-ai.github.io/ha-mcp/star-history/light.svg" />
  <img alt="Star history chart for homeassistant-ai/ha-mcp" src="https://homeassistant-ai.github.io/ha-mcp/star-history/light.svg" />
</picture>
