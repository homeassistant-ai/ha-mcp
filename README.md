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

  <p align="center"><b>HA-MCP connects your AI assistant to Home Assistant.</b></p>
  <p align="center">Say what you want in plain words, and Claude, ChatGPT or another assistant builds, changes and troubleshoots your smart home for you.</p>

  <p align="center">
    <a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=homeassistant-ai&amp;repository=ha-mcp&amp;category=integration"><img src="https://my.home-assistant.io/badges/marketplace_repository.svg" alt="Open HA-MCP in the Home Assistant Marketplace" height="40"></a>
  </p>
  <p align="center">Other ways to install, and setup steps for your AI app:</p>
  <p align="center">
    <a href="https://homeassistant-ai.github.io/ha-mcp/setup/"><img src="https://img.shields.io/badge/Open_Setup_Wizard-4A90D9?style=for-the-badge" alt="Open Setup Wizard"></a>
  </p>
</div>

<!-- How this page is built. Please keep it friendly, inviting and simple.
Top: one paragraph each for the key sentence, the explanation, the main button and the second way.
Sections: a heading, one or two plain sentences, then the content. Details go into a collapsed block, long ones into docs/.
The integration always comes before other ways to install. Every main section starts after a horizontal line. A sentence above a button says what the button is for. -->

---

![Demo with Claude Desktop](https://raw.githubusercontent.com/homeassistant-ai/ha-mcp/master/docs/img/demo.webp)

---

## 💬 What Can You Do With It?

Just talk to your AI assistant. Some examples:

| You Say | What Happens |
|---------|--------------|
| *"Create an automation that turns on the porch light at sunset"* | Creates the automation with proper triggers and actions |
| *"Add a weather card to my dashboard"* | Adds the card to your dashboard |
| *"The motion sensor automation isn't working, debug it"* | Analyzes execution traces, identifies the issue, suggests fixes |
| *"Make my morning routine automation also turn on the coffee maker"* | Reads the existing automation, adds the new action, updates it |
| *"Create a script that sets movie mode: dim lights, close blinds, turn on TV"* | Creates a reusable script with the sequence of actions |

Spend less time configuring, more time enjoying your smart home.

---

## 🧩 How It Works

![You ask for a phone alert when a leak sensor goes offline. Your AI app uses HA-MCP to create an automation. Home Assistant sends the alert even after you close the chat.](https://raw.githubusercontent.com/homeassistant-ai/ha-mcp/master/docs/img/how-it-works.svg)

You keep using the AI app you already know. HA-MCP gives it the tools to work with your Home Assistant. The two talk over **MCP** (Model Context Protocol), an open standard for connecting AI apps to other software, so any AI app that supports MCP will do.

---

<!-- The configuration error message links to this old section name. -->
<a name="-installation"></a>

## 🚀 Get Started

The **HA-MCP integration** runs the full server inside Home Assistant, on every installation type. You need **Home Assistant 2026.12.1 or newer** and an **administrator account**. You can also [try it in a test environment](docs/test-environment.md) first.

Start with this button, then follow the three steps:

<p>
<a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=homeassistant-ai&amp;repository=ha-mcp&amp;category=integration"><img src="https://my.home-assistant.io/badges/marketplace_repository.svg" alt="Open HA-MCP in the Home Assistant Marketplace" height="40"></a>
</p>

1. **Install and restart.** [Open HA-MCP in the Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=homeassistant-ai&repository=ha-mcp&category=integration), select **Install**, then restart Home Assistant. Already reading this in the Marketplace? Select **Install** right there.
2. **Add HA-MCP Server and follow the prompts.** Go to **Settings → Devices & Services → Add Integration**, search for **HA-MCP** and choose **HA-MCP Server**. The form first asks for an access token, a kind of password for programs, and explains how to create one. It also asks how your AI app may connect. Both ways start disabled, so pick at least one:
   - **Network access: Local network** for an app on a device in your home network.
   - **Remote access through Home Assistant** for an app that connects over the internet, such as claude.ai or ChatGPT. **Secret URL** is the simplest choice. This needs Nabu Casa (a paid subscription) or another way to reach your Home Assistant from outside.
3. **Connect your AI app.** Copy the connect URL from the entry's **Configure** screen and treat it like a password. For an app at home, take the one marked **(direct access)**; it needs **Network access: Local network** from step 2. For remote access, take the `https://` one with the address you use away from home. With your own domain instead of Nabu Casa, first enter it there under **External URL**, save, and open the screen again. The [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/?method=ha-component) shows where to paste it. Then ask your assistant: *"Can you see my Home Assistant?"*

Prefer to be guided? The **Setup Wizard** shows these steps for your AI app: Claude, ChatGPT, Gemini CLI, Open WebUI, VS Code, Cursor and more.

<p>
<a href="https://homeassistant-ai.github.io/ha-mcp/setup/?method=ha-component"><img src="https://img.shields.io/badge/Open_Setup_Wizard-4A90D9?style=for-the-badge" alt="Open Setup Wizard" height="40"></a>
</p>

<details>
<summary><b>Installation details: safer account, connect URLs, versions, manual install</b></summary>

**A separate account is safer.** A token on your own account works from anywhere if it leaks, and the server's changes show under your name. Instead, you can create an account just for HA-MCP under **Settings → People → Add person** with **Allow login**, **Local access only** and **Administrator** on. In step 2, enter its user name and password instead of a token; HA-MCP creates its token. Never use your own login for this.

**Supported versions.** Of the versions from 2026.12.1 on, the current stable release is supported, and the next beta while one is out. See [compatibility details](docs/in-process-server.md#requirements).

**Marketplace.** Accept its first-run warning when you open it for the first time. HA-MCP is in the default catalog, so installing it and receiving its updates do not require connecting GitHub or adding a custom repository. Already installed from the earlier `homeassistant-ai/ha-mcp-integration` repository? It keeps receiving the same releases. Keep GitHub connected in the Marketplace for its background checks on that custom repository. Older installed releases may still appear as **HA-MCP Custom Component**; searching for **HA-MCP** matches both names.

**Remote sign-in.** With **Secret URL**, the URL itself is the credential. Choose **Home Assistant sign-in** under **Remote access through Home Assistant** to require a Home Assistant account login instead. You can change this later on the Configure screen under **Authentication mode** (`ha_auth`).

**Configure screen.** You find it under **Settings → Devices & Services → “HA-MCP — Manage Home Assistant with AI” → HA-MCP Server → Configure**. A notification confirms the server started and points you there.

**Connect URL.** The Configure screen gives you a Home Assistant webhook URL for remote clients — `https://<your-ha-domain>/api/webhook/<webhook-id>` through Nabu Casa or any reverse proxy already pointed at Home Assistant (locally, `http://<ha-host>:8123/api/webhook/<webhook-id>`). For clients on the same network, the server is also reachable directly at `http://<ha-ip>:9584/private_<random>`.

- **Replaces other install methods:** the in-process server is a complete, standalone ha-mcp install — it takes the place of the app (add-on), Docker, and standalone Python and Local stdio methods.
- **Local only?** Leave remote access disabled at setup (or turn off **Remote access via webhook** in the entry options) — no webhook is registered at all, while the direct port and sidebar panel keep working.
- **Settings panel:** while the server runs, an admin-only **HA-MCP** panel appears in the Home Assistant sidebar for managing tools, feature flags, backups, and themes. You can export and import your settings there to [move between the mirror and catalog installations](docs/FAQ.md#do-i-need-to-move-from-homeassistant-aiha-mcp-integration-to-the-catalog-listing) or [from the app, Docker or a standalone server](docs/FAQ.md#can-i-move-my-settings-between-the-app-docker-standalone-and-the-in-process-server).
- **Manual install (no Marketplace):** download `ha_mcp_tools.zip` from the [latest release](https://github.com/homeassistant-ai/ha-mcp/releases/latest) and extract it into `config/custom_components/ha_mcp_tools/`, then restart and add the integration as above. Don't copy the folder from this repository: files it needs are only in the ZIP. The file `manifest.json` must end up directly in `ha_mcp_tools`. To update, delete that folder first.

The component's second entry type, the **File & YAML services entry** (**HA-MCP File & YAML Tools**), is only needed here if you enable ha-mcp's opt-in file and YAML editing tools (feature flags, off by default) — skip it otherwise; you can add it later at any time.

</details>

[Full in-process server documentation →](docs/in-process-server.md)

<details>
<summary><b>Supported setups: one server, several clients, simultaneous edits</b></summary>

- **One server per Home Assistant.** The component's in-process server entry, the app, and the Docker and PyPI HTTP servers are independent ways to run the same server. Running two against one instance is not supported; the component's File & YAML Tools entry next to an external server is fine. Keeping two entries for the same server in one client (for example a local `uvx --python 3.14 ha-mcp@latest` entry alongside an app or component URL) is a known cause of connection hangs.
- **No per-client Home Assistant access.** ha-mcp has no accounts of its own: clients that share one server share its Home Assistant access, even when a remote-access sign-in decides who may connect. [OAuth mode](docs/OAUTH.md) (`ha-mcp-oauth`) lets each user enter their own Home Assistant token instead; it runs on the standalone Docker/PyPI server only and is an advanced beta feature, not recommended for regular use.
- **Concurrent writes.** Several clients writing at once, and parallel calls to the same write tool, are not officially supported, even where the server allows them. `ha_tool_concurrency` (`HA_TOOL_CONCURRENCY`) caps Home Assistant tool calls across the whole server; it cannot tell clients apart and does not make simultaneous edits safe.

</details>

### Other installation methods

Using the integration? Skip this section. Run only one HA-MCP server per Home Assistant.

> **Install the integration here too.** It is highly recommended for the app, Docker and every other server: without it, HA-MCP can do much less. New features are built for the integration, and the reduced replacements used without it are no longer improved. Next to one of these servers, add its **HA-MCP File & YAML Tools** entry, not **HA-MCP Server**.

<details>
<summary><b>🔌 Add the integration to an app, Docker or other server</b></summary>

1. [Install HA-MCP from the Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=homeassistant-ai&repository=ha-mcp&category=integration) and restart Home Assistant.
2. Go to **Settings → Devices & Services → Add Integration**, search for **HA-MCP** and choose **HA-MCP File & YAML Tools**.
3. Keep the server and the integration on the same version. After a server update, update HA-MCP in the Marketplace too and restart Home Assistant.

The entry does not turn on the file and YAML tools by itself. They stay off until you enable these [beta features](docs/beta.md). [More about the integration next to another server →](docs/FAQ.md#using-it-next-to-the-app-docker-or-another-server)

</details>

<details>
<summary><b>🏠 Home Assistant app (add-on)</b></summary>

Prefer to run ha-mcp as a Home Assistant **app (add-on)**? On **Home Assistant OS** and **Supervised** installs it is a close second — no access token to manage, and it works with Claude Desktop, Claude.ai, ChatGPT, and any other MCP client on your local network or configured for remote access.

1. Add the repository to your Home Assistant instance:

   [![Add Repository](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fhomeassistant-ai%2Fha-mcp)

   If that opens the App store without an add-repository dialog (a [known Home Assistant issue](https://github.com/home-assistant/my.home-assistant.io/issues/698)), add it manually: **Settings → Apps → Install app → ⋮ → Repositories**, then paste `https://github.com/homeassistant-ai/ha-mcp`.

2. Install **"Home Assistant MCP Server"** from **Settings → Apps → Install app** and click **Start**.
3. Open the **Logs** tab to find your unique MCP URL.
4. Connect your AI client to that URL — **no token or credential setup needed**.

[Full app documentation →](homeassistant-addon/DOCS.md)

</details>

<details>
<summary><b>🐳 Docker, PyPI and other standalone servers</b></summary>

These standalone servers run outside Home Assistant, for advanced setups such as a separate host or a server you manage yourself. The [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) generates the exact client-specific config for each.

Running the server on the same machine as your AI client? Unless another machine needs to connect, bind it to that machine: `MCP_HOST=127.0.0.1` for uvx/pip, or `-p 127.0.0.1:8086:8086` for Docker. See [SECURITY.md](SECURITY.md#local-network-is-the-trusted-zone-for-standard-mode).

- **Docker (HTTP server):** run `ghcr.io/homeassistant-ai/ha-mcp` in HTTP mode, pointed at your Home Assistant URL and a long-lived token (an administrator's is recommended; non-admin tokens work with limitations), and connect your client to its secret URL. See the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) for the full command and per-client config.
- **PyPI / uvx (HTTP server):** run the published `ha-mcp` package with `uvx --python 3.14 --from ha-mcp@latest ha-mcp-web` (or run `ha-mcp-web` after installing with pip) as a streamable-HTTP server the same way. Details in the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/).
- **Local stdio (deprecated and unsupported):** the AI client launches HA-MCP directly. Existing users can [migrate their settings](https://homeassistant-ai.github.io/ha-mcp/setup/#migrate-local-stdio) to the integration (recommended) or to a standalone server.
- **OIDC authentication:** gate remote access behind an external identity provider (Authentik, Keycloak, Auth0, etc.) instead of a secret URL — all authenticated users share the server's Home Assistant credentials. See [OIDC Mode](docs/oidc.md).

</details>

<details>
<summary><b>🌐 Remote access (Nabu Casa / Webhook Proxy app / OpenAI Tunnel)</b></summary>

> **Using the HA-MCP Server entry of the integration?** You do not need the **Webhook Proxy** — that entry has its own built-in webhook for remote access (see **Get Started** above). The proxy is for the **app** (it can also front another external server via its `mcp_server_url` option). The **OpenAI Tunnel** below is different: it applies to **any** install method when Home Assistant isn't publicly reachable at all (no Nabu Casa or reverse proxy).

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

### Settings

HA-MCP has its own settings page. There you choose which tools your assistant may use, turn on Read Only Mode, tool approvals and beta features, and manage automatic backups. Where you find it depends on the installation:

| Installation | Settings page | More settings |
|---|---|---|
| **Integration** | **HA-MCP** in the Home Assistant sidebar (administrators only) | **Settings → Devices & Services → HA-MCP → HA-MCP Server → Configure**: network and remote access, sign-in, connect URLs |
| **App (add-on)** | **Open Web UI** on the app's page | The app's **Configuration** tab |
| **Docker or PyPI** | Your MCP URL with `/settings` at the end | Environment variables |

[More about the settings page](docs/FAQ.md#how-do-i-open-the-ha-mcp-settings-page). Having issues? The **[FAQ & Troubleshooting](https://homeassistant-ai.github.io/ha-mcp/faq/)** page can help.

---

## 🧪 Try HA-MCP in a Test Environment

Rather not start with your own home? An AI coding agent can set up a separate Home Assistant with demo devices for you. You need a coding agent such as Claude Code or Codex, plus Docker or a free GitHub account.

<details>
<summary><b>Show the prompt for Claude Code, Codex or another coding agent</b></summary>

It checks what you already have and tells you what is missing.

```text
Help me try HA-MCP on a throwaway Home Assistant. Follow
https://github.com/homeassistant-ai/ha-mcp/blob/master/docs/test-environment.md
Ask me before you install anything, create an account or fork, or start it.
Do not connect to my real Home Assistant.
```

</details>

[Set it up yourself with Docker or on GitHub →](docs/test-environment.md)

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

---

## 🆚 HA-MCP vs. Home Assistant's built-in MCP Server

Home Assistant has its own [MCP server](https://www.home-assistant.io/integrations/mcp_server/). With an administrator account, it can do much more than voice control. HA-MCP goes further when you want your assistant to **build** things.

| What your assistant can do | Built-in MCP Server | HA-MCP |
|------------|:-------------------:|:------:|
| Control devices and read their states | Yes | Yes |
| Reach devices you have not exposed to Assist | Only with an administrator account | Yes |
| Read logs and automation traces | Yes | Yes |
| Look up past states and values | Only long-term statistics, for example of temperature sensors | Yes |
| Organize areas, floors, labels, devices and entities | Yes | Yes |
| Add integrations and fix repair issues | Yes | Yes |
| Create and edit automations, scripts and scenes | No, only read and run them | Yes |
| Build and edit dashboards | Only the Energy settings | Yes |
| Create helpers | Some, such as groups and templates | Yes, also toggles, timers and schedules |
| Look at camera pictures | No | Yes |
| Install apps and Marketplace downloads | No | Yes |
| Wait for your approval before it uses certain tools | No | Yes, if you turn it on |

*Compared with Home Assistant 2026.12.*

**Rule of thumb:** The built-in server is a good start for controlling, checking and organizing your home. Choose HA-MCP when your assistant should also build automations and dashboards for you.

---

## 🧠 Built-in Best Practices

HA-MCP brings the [Home Assistant Agent Skills](https://github.com/homeassistant-ai/skills) with it: guidance that teaches your assistant to prefer native options over templates, pick the right helper and choose the right automation mode. There is nothing to install.

Your assistant reads them with the `ha_get_skill_guide` tool. By default, calling services and writing automations, scripts, scenes, helpers, dashboards, YAML or Assist pipelines stay blocked until it has done so. The settings page lists these tools under **Strict best-practices mode**. Apps that support MCP resources can also read the skills as `skill://` resources.

---

<!-- Released versions link to these two old section names. -->
<a name="smaller-or-local-llms-ollama-etc"></a><a name="per-url-tool-catalog"></a>

## 🔍 Smaller or Local LLMs

If a smaller or local model (Ollama, for example) can't see the tools or your Home Assistant, it may be struggling with the whole tool list at once. Turn on **tool search** on the settings page, and raise the model's context window above its default.

[Tool search, a separate tool list per app, and read-only connections →](docs/tool-discovery.md)

---

## 🧪 Dev Channel

Want early access to new features and fixes? Dev releases (`.devN`) are published on every push to master.

**[Dev Channel Documentation](docs/dev-channel.md)** — Instructions for pip/uvx, Docker, and Home Assistant app.

---

## 🤝 Contributing

For development setup, testing instructions, and contribution guidelines, see **[CONTRIBUTING.md](CONTRIBUTING.md)**.

For comprehensive testing documentation, see **[tests/README.md](tests/README.md)**.

---

## 🔒 Privacy

HA-MCP runs on your own hardware. What your AI assistant reads through it, such as device names, states and automations, goes to your AI app. With a cloud assistant like Claude or ChatGPT, that data leaves your network and is subject to the provider's privacy policy.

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

---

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
