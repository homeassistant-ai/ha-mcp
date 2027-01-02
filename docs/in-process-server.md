# Run the MCP server inside Home Assistant

The **HA-MCP integration** (`ha_mcp_tools`) can run the **full ha-mcp server
in-process**, inside the Home Assistant application, and expose it remotely
through a Home Assistant webhook. This is one of the ways to run ha-mcp, and
the recommended one. It
is a complete, standalone ha-mcp install. It replaces the app (add-on), Docker,
and uvx/PyPI (stdio) server; it does not add to them. Run only one ha-mcp
server; never run the in-process server alongside another install.

The in-process server is one of **two config-entry types** the component offers.
The other is the **File & YAML services entry** (**HA-MCP File & YAML Tools**),
the privileged file / YAML services. The two are complementary and independent: you can add
either, or both, under the one integration. See [Relationship to the
File & YAML services entry](#relationship-to-the-file--yaml-services-entry) below.

## Who it's for

- **Home Assistant Container users** can run ha-mcp inside the official Core
  image on their Docker host. Apps require the Supervisor.
- **Home Assistant OS users** can run the server inside Core or install the
  separate HA-MCP app.

These are Home Assistant's two [supported installation methods](https://www.home-assistant.io/installation/).
Home Assistant [ended support for the Core virtualenv and Supervised installation methods in 2025.12](https://www.home-assistant.io/blog/2025/12/03/release-202512/).
The bundled native packages target only the official Home Assistant images.
If you still run Core in a Python virtual environment, you must install the
matching native packages and any other missing HA-MCP dependencies yourself.

The server reaches the internet through a Home Assistant webhook, so the connect
URL works through **Nabu Casa remote UI** (or any reverse proxy pointing at Home
Assistant) with no separate tunnel or port forwarding. The Webhook Proxy app
uses the same mechanism.

## How it works

Once the in-process server config entry exists, it:

1. Loads the server and its bundled dependencies from the installed component.
   Each Core process unpacks the pure-Python wheels into its temporary directory
   on first use. HAOS mounts that directory with `noexec`, so the server unpacks
   native wheels into a fresh private directory under `/config/.cache/ha_mcp_tools/`.
   Core excludes `.cache/` from backups. A normal shutdown removes the directory.
   The next server start removes leftovers from a crash and loads a fresh copy.
2. Connects to Home Assistant's own listener (loopback, or the listen address
   you restricted it to) with an administrator account's long-lived access
   token. Setup creates the token from that account's login, or you paste it in.
3. Runs the server on its own thread so a slow tool call can never stall Home
   Assistant's event loop.
4. Registers a Home Assistant webhook that forwards MCP traffic to the server.
   Remote clients reach it with the webhook URL as the secret.

The server starts in the background, so it never delays Home Assistant startup.

The bundle generator checks the runtime dependencies in `uv.lock` against
the exact package pins installed in the official Core image. Other dependencies
use private imports, with three exceptions covered by
[focused boundary tests](../tests/src/unit/test_component_shared_boundaries.py).

| Shared package | What crosses the boundary |
| --- | --- |
| `typing-extensions` | Core's Pydantic builds the MCP request model from the SDK's `TypedDict`. |
| `certifi` | HA-MCP's HTTP client uses Core's TLS context and its certificate authorities. |
| `pydantic-core` | FastMCP hands a native `PydanticCustomError` to Core's Pydantic when renaming a tool argument in a validation error. Pydantic pins its native library exactly. |

## Requirements

The minimum is Home Assistant 2026.12.1. The current stable Home Assistant
release is officially supported. The [dev channel](dev-channel.md) usually
supports the current beta, and can need it.
The Marketplace enforces the minimum of the version you install.

## Setup

In the navigation paths below, older installed releases use **HA-MCP Custom
Component** where the new release uses **HA-MCP — Manage Home Assistant with AI**.
Searching for **HA-MCP** finds either name.

1. **Install the component.** In the built-in **Marketplace**, accept its
   first-run warning, search for **HA-MCP**, and install **HA-MCP — Manage Home Assistant with AI**.
   It is in the default catalog, so installs need no
   connected GitHub account or custom repository.
   An install from the earlier
   `homeassistant-ai/ha-mcp-integration` mirror keeps receiving the same
   releases; keep GitHub connected for background checks on that custom
   repository. Keep it on that one repository: the Marketplace allows one
   listing per integration, so do not also download the main repository over
   it (`ha_manage_hacs` routes a download of either to the installed one). Or,
   without the Marketplace, download `ha_mcp_tools.zip` from the
   [latest release](https://github.com/homeassistant-ai/ha-mcp/releases/latest) and
   extract it into `config/custom_components/ha_mcp_tools/`. Don't copy the folder
   from this repository: files it needs are only in the ZIP. The file
   `manifest.json` must end up directly in `ha_mcp_tools`. Restart Home Assistant.
2. **Add the in-process server entry.** Go to **Settings → Devices & Services →
   Add Integration**, search for **HA-MCP**, and choose **HA-MCP Server** on
   the menu that appears. The server acts with an
   administrator account's permissions, so the form asks for one of two
   things:
   - **An administrator access token.** Your own works: open your profile
     (your name at the bottom of the sidebar), select the **Security** tab, and
     under **Long-lived access tokens** select **Create token**. It also works
     from outside your home network if it ever leaks, and Home Assistant
     records the server's changes under your name.
   - **The login of an account made just for HA-MCP** (safer). Create it under
     **Settings → People → Add person** with **Allow login**, **Local access
     only** and **Administrator** on, the way you would make one for an MQTT
     client, then enter its user name and password. HA-MCP creates its token,
     named **HA-MCP Server**, so nobody has to log in as it, and does not keep
     the password. Its token works only from your local network, where the server
     runs, and Home Assistant records the server's changes under that account.
     Never enter your own login there: to use your own account, paste its
     token. The login does not ask for the account's multi-factor code; only an
     administrator can open this form.

   The form also asks how MCP clients may reach
   the server: **Remote access through Home Assistant**
   (disabled by default; choose Home Assistant sign-in, legacy OAuth or the
   secret URL to let clients connect through a webhook) and **Network access**
   (this machine only by default; choose local network to let devices on your
   network use the direct port). Submit the form to create the entry and start
   the server. (If you already have
   the **HA-MCP File & YAML Tools** entry, use the same **Add Integration** flow;
   the two entries appear together under the one integration tile.)
3. **Copy your connect URL.** As soon as the server starts, a notification titled
   **HA-MCP Server** confirms it is running and points you to the URL. The
   connect URL itself is on the entry's **Configure** screen (**Settings →
   Devices & Services → “HA-MCP — Manage Home Assistant with AI” → HA-MCP Server → Configure**),
   which only administrators can open, because the URL is the credential. The
   notification and the Home Assistant log never show the URL: every signed-in
   user can see notifications, and the server's own log tools pass the log to
   connected MCP clients.
4. **Connect your MCP client** to that URL.

To pause the server, **disable** its config entry (**Settings → Devices &
Services → “HA-MCP — Manage Home Assistant with AI” → HA-MCP Server → ⋮ → Disable**);
re-enable it to start it again. Removing the entry stops the server; the token
you entered stays valid until you delete it from your profile.

## Connect URLs

The server is reached through a Home Assistant webhook whose id is your secret
(it looks like `mcp_` followed by a long random string):

- **Remote (Nabu Casa or any external URL):**
  `https://<your-nabu-casa-domain>/api/webhook/<webhook-id>`
- **Local network:**
  `http://<home-assistant-host>:8123/api/webhook/<webhook-id>`

The server is also reachable directly on its own port (default - same model
as the app), bypassing the webhook, at the secret path (which looks like
`/private_<random>`):

- **Direct LAN access:** `http://<home-assistant-ip>:9584/private_<random>`

Set **Network access** to `127.0.0.1` to turn direct access off and keep only
the webhook and panel paths. The entry's Configure screen lists all connect
URLs: the webhook forms and, whenever direct access is on, the direct URL.

## Chat with the toolset from Home Assistant (conversation agents / voice)

While the server is running, its toolset is also registered as a Home
Assistant **LLM API** named after the entry. Any conversation agent (OpenAI,
Google Generative AI, Anthropic, Ollama, or any other integration that
supports LLM APIs) can select it, with the cloud or local LLM of your choice:

1. Add a conversation-agent integration (for a fully local setup: **Ollama**).
2. In that agent's settings, under **Control Home Assistant**, select
   **HA-MCP Server (tool search)** (alongside or instead of the built-in
   **Device control** API).
3. Talk to the agent from the **Assist chat** dialog, the companion apps, or a
   **voice satellite** whose pipeline uses that agent. A request such as "create
   an automation that turns off the lights when everyone leaves" now runs
   through the ha-mcp tools.

### Exposure modes

The **Conversation-agent tool exposure** option picks the shape agents get:

- **Tool search** (default): a compact API with the pinned tools directly, plus
  `ha_search_tools` (finds tools for a task as one-line summaries and returns
  a tool's full description and schema by name) and `ha_call_tool` (runs one).
  It keeps the agent's context small and works with modest local models.
- **Full catalog**: every exposed tool listed directly with its schema.
  Gives large-context models better tool selection, at ~10× the prompt cost.
- **Both**: registers the two APIs side by side, and each agent picks its own
  in the selector. One server serves both; nothing runs twice.

### Per-tool exposure

You choose which tools agents may see, per tool, in the **HA-MCP settings
panel** (the new **LLM API** toggle next to enabled/pinned/security-gated).
**Beta** tools, **developer-mode** tools, and the **restart / reload / backup**
family are hidden by default. Agents cannot see a hidden tool (it is absent
from the catalog and from search results), but your regular MCP clients can
still use it fully. Hiding a tool takes effect on its next call, with no
restart. Showing one takes effect in the agent's next conversation, since Core
keeps an agent's tool list for the whole conversation. A tool disabled globally
is off for everything, everywhere; the security gate and Read Only Mode apply
to agent calls exactly as to any MCP client.

Notes:

- No MCP client, external URL, or token is involved: the agent reaches the
  server over loopback inside Home Assistant.
- Home Assistant conversation agents cap tool iterations per turn (around
  ten), so a very complex build may need a follow-up prompt to continue.
- Each tool carries its title and its read-only / destructive / idempotent /
  open-world hints, so agents and approval prompts can tell a lookup from a
  change.
- Home Assistant has its own administrator-only **Home Assistant** API, whose
  tools (logs, history, templates, search, integrations, system
  health) overlap some of this toolset. Selecting both on one agent works:
  Core prefixes only tool names that clash, with the API's ID.
- When Home Assistant’s built-in MCP server is enabled, **Settings → System → AI**
  lists `/api/mcp/<api-id>` for this conversation-agent toolset. Administrators
  can reach it over MCP, and the **LLM API** toggles set which tools it
  exposes for Assist chat and voice. Do not use this URL for an external
  ha-mcp client. Copy the [connect URL](#connect-urls) from **HA-MCP Server → Configure**.

**Security:** the toolset runs with the server's admin access. Selecting it
on an agent hands that power to everyone who can talk to that agent,
including anyone within earshot of a voice satellite using it. Keep it off
pipelines where that is not intended.

To remove the API from every agent's selector entirely, turn off
**Conversation-agent LLM API** in the entry's [options](#options).

## Settings panel ("HA-MCP" in the sidebar)

While a server entry is running, the integration adds an **HA-MCP** panel
to the Home Assistant sidebar. It opens the server web settings UI (tool
enable/disable/pin, feature flags, backups, themes) without the loopback URL,
like the app's "Open Web UI" button.

The panel is admin-only. Opening it starts a short-lived session for your
Home Assistant login, and every request re-checks that the account is still
an active administrator. No token or secret ever appears in a URL. The secret
path stays on the loopback side of the proxy, except in the settings export
file an administrator downloads on purpose.

Open **Advanced integration settings** from the Tools tab, then select the gear next to **HA-MCP Server** to see the connection URL, change how clients connect, or turn off the startup notification. The startup notification also links directly to that integration page.

## Independent from the app

The in-process server and the Home Assistant MCP Server app are completely
independent: neither requires the other, and there is nothing to configure
between them. The in-process server defaults to port **9584** while the app
uses **9583**, so an existing app install does not conflict.

## Options

Open **Settings → Devices & Services → “HA-MCP — Manage Home Assistant with AI” → HA-MCP Server → Configure** to change these. Saving the options reloads the server to
apply the changes. A change to the OAuth callback list alone applies to the
next sign-in without a reload, and **Turn access off after a restart** applies at
the next Home Assistant start. (The **HA-MCP File & YAML Tools** entry's own
Configure screen holds its extra file paths and extra YAML write keys.)

| Option | Default | What it does |
|--------|---------|--------------|
| **Server port** | `9584` | Local TCP port the server listens on. `9584` avoids the app's `9583` so an existing app install does not conflict. |
| **Network access** | this machine only (`127.0.0.1`) for new installs | `127.0.0.1` restricts direct access to the Home Assistant machine. Local network makes the port reachable on your LAN with the secret path as the credential, like the app: over IPv4, and over IPv6 from the local network only (extra IPv6 networks can be allowed under **Extra IPv6 networks allowed** in the settings panel). The webhook and panel work either way. Entries created before setup asked for it keep local network unless you change it. |
| **Authentication mode** | as chosen at setup (`ha_auth` when remote access was left disabled) | `none`: the secret webhook URL is the credential. `ha_auth`: clients sign in with your Home Assistant account. `legacy`: self-hosted OAuth with a static Client ID + Secret, for clients that need a credential to paste. See [Security](#security). |
| **Home Assistant URL for the server (advanced)** | empty (derived from your HA's http config) | How the in-process server reaches Home Assistant. Empty derives the URL from your instance's real port, SSL setting and listen address: loopback by default, or the first listen address when you restricted them under HTTP server settings. The server reaches an SSL-enabled HA with certificate verification off, since its certificate names its hostname, not this address. The `ha_auth` sign-in always uses the derived route for its token exchange. Set a value only when the server must take a different route entirely. |
| **Remote access via webhook** | off for new installs (as chosen at setup) | Turn off for local-only mode: the webhook is never registered, so Home Assistant (including Nabu Casa) cannot reach the server at all. Direct port access and the sidebar panel keep working. |
| **Turn access off after a restart** | off | Start with the **Access** switch off after every Home Assistant restart, instead of keeping its last state. Enable the switch first: while it is disabled, nothing can turn access back on. See [Turning access on and off](#turning-access-on-and-off). |
| **Conversation-agent LLM API** | on | Offers the toolset to Home Assistant conversation agents; see [Chat with the toolset](#chat-with-the-toolset-from-home-assistant-conversation-agents--voice). Enabling only makes it selectable per agent; turn off to remove it from every agent's selector. |
| **Conversation-agent tool exposure** | `tool_search` | Shape of the toolset agents get: compact tool-search API (default), the full catalog, or both side by side (choose per agent). See [Exposure modes](#exposure-modes). |
| **External URL (optional)** | empty | Shown as the primary connect URL, for your own domain / reverse proxy (e.g. `https://ha.example.com`). Opening it should reach your HA login page. It must not contain a port like `:8123` (any port breaks remote MCP clients). Empty = Nabu Casa / local automatically. |
| **Custom webhook secret (optional)** | empty | Replaces the random webhook secret in `/api/webhook/<secret>`. The URL is the credential, so use a long, hard-to-guess value. |
| **Custom direct-access path (optional)** | empty | Replaces the random `/private_...` path on the server port. Same rule: the path is the credential. |
| **Regenerate connect secrets now** | off | One-time action: creates fresh random values for both secrets. The old connect URLs stop working at once, and the two overrides are cleared. |
| **Allowed OAuth callback URLs** | the common clients' callbacks (below) | In `none` mode, the only callback URLs an OAuth sign-in is sent back to. Also editable in the **HA-MCP** sidebar panel under **Server Settings → Remote access**. See [Security](#security). |
| **Allow any OAuth callback URL** | off | In `none` mode, accept any well-formed callback instead of only the **Allowed OAuth callback URLs**. See [Security](#security). |

### Server updates

Update the integration under **Settings → System → Updates**, then restart Home Assistant. The Marketplace download includes the matching server. For a manual update, replace the complete component directory with the contents of the new release's `ha_mcp_tools.zip` and restart.

HA-MCP is in the default catalog, which the Marketplace refreshes every six
hours without a GitHub connection. Custom repositories, including the
`homeassistant-ai/ha-mcp-integration` distribution mirror, still need a GitHub
connection for the Marketplace's 48-hour background checks. To have a newly
updated server ask for a repository refresh right away, turn on **Refresh the component in the Marketplace after an update** in
the settings panel under **Server Settings → Operations**. Installs that already did
this before it became optional keep it on.

**Development builds** follow the main branch. To receive them, turn on the
**Pre-release** switch of the HA-MCP repository (on its Marketplace device,
where the entity starts disabled). Turn the switch off to receive the next stable release.

A branch or pull request has no release. The [dev environment](dev-ha-env.md) builds it from source and follows a switch ref for later commits. Use a snapshot branch to test a Marketplace install or update.

### Upgrading from component 2.x

The component and server now share one version, so the component version jumps
from 2.x to 9.x. Existing credentials, connection secrets and effective settings
stay as they were, including settings inherited from defaults. The safer network
defaults apply to newly created server entries.

**Update controls change:** the **Release channel** and **Automatic server
updates** options and the server update entity are gone (the entity is removed
from the registry on the first start). A 2.x install on the `dev` channel moves
to the stable server with this release; turn on the **Pre-release** switch in the
Marketplace to keep receiving development builds.

**Existing OAuth clients may need configuration:** in secret-URL (`none`) mode,
the callback allowlist applies to existing installations too. A client whose
callback is not listed cannot complete its next sign-in. Under **Settings →
Devices & services → HA-MCP Server → Configure**, add its exact callback URL to
**Allowed OAuth callback URLs**. The common clients' callbacks are included by
default; other clients may need an entry. This allowlist change does not affect
connections that use only the webhook URL, or clients using Home Assistant or
legacy OAuth authentication. See [Security](#security) for loopback callback matching.

### Local-only mode

Turn **Remote access via webhook** off to keep the server unreachable through
Home Assistant entirely. With no webhook, there is no Nabu Casa path and no
`/api/webhook/...` endpoint. You keep direct access on the server port (with
the secret path) and the admin-only sidebar panel.

### Turning access on and off

The **HA-MCP Server** device has an **Access** switch. It is disabled by
default, because a service call with `entity_id: all` (an automation or an
agent turning off every switch, for example) reaches every enabled switch. To
use it, enable it on the device page; Home Assistant reloads the entry about 30
seconds later, which restarts a running server once. Turning the switch off
closes every way into the server at once: the webhook and its `/readonly` and
`/catalog/<mode>` aliases (including the Nabu Casa path), the direct port, and the conversation-agent LLM
API. The sidebar panel stays in the sidebar but shows that the server is not
running until access is on again. Turning it on starts the server again, which
takes as long as a normal start; credentials and connect URLs stay the same. If
the start fails, a repair under **Settings → System → Repairs** says why. The
switch still shows on, so to retry, turn it off and on again or call
`switch.turn_on`.

Because it is an ordinary switch, scripts and automations can use
`switch.turn_on` and `switch.turn_off`, and the logbook records which user or
automation changed it. To close access an hour after it was opened, for
example, trigger an automation on the switch being on `for: "01:00:00"`. A
restart (or reloading automations) drops that pending timer, so turn on **Turn
access off after a restart** if access must never outlast a restart; otherwise
the switch keeps its last state. That option also applies when a server entry
that was disabled when Home Assistant started is enabled.

The switch is a configuration entity, so Assist does not expose it by default.
If you expose it, a conversation agent or voice satellite can turn access on.
Do not disable the switch entity while access is off: nothing can turn access
back on until you enable the entity again.

The same device also has a **Read Only Mode** switch, disabled by default. It
controls the setting of the same name in the HA-MCP settings panel: on blocks
writes, and off permits them. Enable the entity on the device page to use it in
scenes and automations. Like the Access switch, Assist does not expose it by
default; exposing it would let a conversation agent or voice satellite remove
the write restriction. Its state persists across restarts, and a panel change
appears on the entity within its 30-second polling interval. Turning it on
takes effect on the next tool call, without restarting the server. When the
`READ_ONLY_MODE` environment variable is set, that environment value wins and
the switch refuses changes until you remove the variable. The `/readonly`
connection stays read-only even while **Read Only Mode** is off.

Because both controls are disabled by default, an automation that turns all
enabled switches off changes neither setting on an install that did not opt in.
After enabling them, an everything-off scene closes access and turns **Read
Only Mode** off. A lock-down scene should explicitly turn **Read Only Mode** on
as well as turn **Access** off. The order does not matter: the Read Only Mode
switch can still persist that safer state while server access is off.

Turning access off does not revoke credentials a client already holds; they
work again as before once access is on. With **Authentication mode**
`ha_auth`, a client holds a Home Assistant token of the administrator who
signed in, usually a refresh token. That token also gets the client into Home
Assistant's own API (a refresh token through the access tokens it issues),
whatever the switch says. To end it, delete it under **Refresh tokens** (or
**Long-lived access tokens**) on the **Security** tab of that administrator's
profile. In `none` and `legacy` mode, rotating the connect secrets (see
[Rotating your connect URL](#rotating-your-connect-url)) cuts every client off
at once, because the old URLs stop working. You can revoke a `legacy`
client's tokens themselves only by also rotating the Client ID / Secret (see
[Security](#security)), then restarting Home Assistant. A rotation saved while access is off files no
repair asking for that restart, because that repair is filed when the server
starts. While access is on, a connected client
can also change the automations that would turn it off.

### Rotating your connect URL

If a connect URL may have leaked, open the entry's options and check
**Regenerate connect secrets now**, then save. This creates a new webhook secret
and direct-access path at once, and every old URL stops working.
Update your MCP clients with the new URL from the Configure screen. (Removing and
re-adding the entry also rotates the webhook secret and direct-access path.)

## Security

The in-process server offers three authentication postures, chosen with the
**Authentication mode** option:

- **`none`: the secret webhook URL is the credential.** The webhook id
  is a high-entropy random string, and anyone who has the full URL can reach the
  server, exactly like the Webhook Proxy app's default. Through Nabu Casa (or
  another HTTPS reverse proxy), the URL travels over TLS. Treat the URL like a
  password: don't share it or paste it where it could be logged.
  Entries created before setup asked for an authentication mode run in this mode.

  Some connectors (claude.ai among them) require an OAuth sign-in even here.
  The server approves it without a login, because the token it issues grants
  nothing, but it sends the sign-in back only to a callback URL on the
  **Allowed OAuth callback URLs** list. The list starts with the published
  callbacks of claude.ai (and its announced claude.com address), Claude Code,
  ChatGPT (`connector_platform_oauth_redirect`) and Gemini Enterprise. For any
  other OAuth client, add the callback URL its sign-in uses, exactly as sent.
  That includes ChatGPT apps that show a per-app `chatgpt.com/connector/oauth/...`
  callback and Microsoft Copilot Studio, whose connectors each have their own
  `global.consent.azure-apim.net/redirect/...` callback. An `http://` loopback
  callback (`127.0.0.1`, `[::1]` or `localhost`) also matches on any port,
  because desktop clients pick a free port per sign-in. A
  sign-in to an unlisted callback stops on a page that names the URL and where
  to add it; registering a client cannot add to the list. Clients that connect
  without an OAuth sign-in step need no entry. Before this list existed, the
  server accepted any callback, so an OAuth client outside the default list that
  worked before needs its callback added after upgrading. To skip managing the
  list, turn on **Allow any OAuth callback URL** in Configure: the server then
  accepts any `https://` callback, or `http://` on a loopback host. The cost:
  your Home Assistant address forwards a crafted sign-in link to any website it
  names, so a phishing link can use it to look like it comes from your Home
  Assistant.
- **`ha_auth`: clients sign in with your Home Assistant account.** Home Assistant
  Core acts as the OAuth authorization server. MCP clients that support OAuth
  (for example claude.ai and ChatGPT) discover the sign-in endpoints
  automatically and authenticate the user against Home Assistant; requests
  without a valid Home Assistant token are rejected. Only **administrator**
  accounts are accepted: the server performs its Home Assistant operations with
  its own administrator token, so a non-admin login is refused rather than
  silently granted admin-equivalent control. There is no separate password or
  credential to manage; you use your existing Home Assistant admin login.
- **`legacy`: a self-hosted OAuth server with a static Client ID + Secret.** For
  clients that need a credential to paste (`ha_auth` also serves
  Google Gemini Spark and GitHub Copilot CLI, so this is a fallback). The
  component runs its own OAuth 2.1 authorization server at the
  Home Assistant root and issues a static **Client ID / Client Secret** to paste
  into the client. The secret *is* the credential and grants admin-equivalent
  access, so guard it like the `none` URL. Tokens are self-issued (1h access /
  30d refresh) and carry no Home Assistant login; **rotating** the credential
  (regenerate toggle, or a custom Client ID / Secret override) invalidates
  outstanding tokens, but only after the Home Assistant restart the repair
  prompts for. See [SECURITY.md](../SECURITY.md#in-process-server-ha_mcp_tools-in-process-server-entry)
  for the full threat model (unauthenticated consent page, permissive redirect
  URIs, route ownership vs the app).

All three postures rely on Home Assistant's own remote access (Nabu Casa / your
reverse proxy) for TLS. If you expose the server to the internet, prefer
`ha_auth`; keep the `none` URL (or a `legacy` Client Secret) strictly private.

The server reaches Home Assistant with an administrator account's long-lived
access token. Setup creates it from the login of an account you chose, or you
paste it in. It is stored in the config entry and handed to the server in memory
(never through the Home Assistant process environment). As with every
deployment, that token's Home Assistant permissions define what the server can
do. The component never creates a Home Assistant account of its own. The token
is checked each time the server starts: a token revoked while the server runs
makes its requests fail until the next start, and an account that loses
administrator rights keeps serving with the reduced rights until then.

Entries created before this change keep the **HA-MCP Server** account and token
an older release created, for as long as both work. If the token is missing,
revoked or expired, or its account is no longer an active administrator, the
server does not start and the repair **HA-MCP needs an administrator access
token** asks for a new one. You can also switch at any time in the entry's options,
with another account's user name and password or a pasted token. Switching
revokes a token HA-MCP created, from a login or by an older release; a token
you pasted stays in its account's profile. The **HA-MCP Server** account an
older release created stays until you remove the entry, or until you delete it
yourself under **Settings → People → Users**. Removing the entry deletes only an
account an older release created. It never touches the account your token
belongs to, but it does revoke a token HA-MCP created from a login.

See [SECURITY.md](../SECURITY.md) for the full threat model.

## Relationship to the File & YAML services entry

The in-process server entry and the **HA-MCP File & YAML Tools** entry are two
config-entry types of the same **HA-MCP integration** (`ha_mcp_tools`). They
can be configured separately: the server works on its own, and most installs
never need the File & YAML entry. Add it only if you enable ha-mcp's opt-in file
and YAML editing tools (feature flags, off by default). Those tools call the
privileged services that entry registers. This applies to every server type:
an external app, Docker, or stdio server as well as the in-process server. Add or
remove it at any time from the same **Add Integration** menu (choose **HA-MCP
File & YAML Tools**); it changes nothing about how the in-process server runs.

The File & YAML Tools entry can run on its own with an external server. A Tools-only install downloads no Python dependencies. The component ships the libraries it uses, and its manifest has an empty requirements list. Only the HA-MCP Server entry starts the bundled server.

The File & YAML Tools device has one diagnostic **Version** sensor, the installed component version, so device-health checks do not report the device as having no entities.

## Troubleshooting

**The server won't start.** If the server fails to start (for example, because
the port is already in use), a repair issue titled
**The HA-MCP in-process server failed to start** appears under **Settings →
Repairs** with the specific reason. Fix the cause (for a port conflict, set a
different **Server port**), then reload the entry (save the options, or use
**⋮ → Reload**) to retry.

**The bundled server cannot be imported.** Open **Settings → System → Repairs**
to see the import error. Redownload the installed HA-MCP version from the
Marketplace, or for a manual install replace the component directory with the
contents of that release's `ha_mcp_tools.zip`. Then restart Home Assistant.

**Nothing happens after updating the component.** Home Assistant loads custom
integration code at startup. After the Marketplace or a manual update delivers a
new version, **restart Home Assistant** for the update to take effect.

**Claude Code cannot sign in with `ha_auth` over `http://`.** Claude Code
sends the sign-in's token request only over HTTPS, or over plain HTTP to
`localhost` or `127.0.0.1`, so a plain `http://` webhook URL on a LAN IP or
hostname fails after you log in. To keep Home Assistant sign-in on a LAN
without HTTPS, forward a local port to Home Assistant on the machine running
Claude Code, for example `socat TCP-LISTEN:8123,bind=127.0.0.1,reuseaddr,fork
TCP:<ha-ip>:8123` (macOS: `brew install socat`) or an `ssh -L` tunnel, and
connect to `http://127.0.0.1:8123/api/webhook/<id>`. Keep the forward running:
token refreshes use it too. Otherwise choose **Secret webhook URL**.

**Reporting a problem without a working connection.** `ha_report_issue` needs a
working MCP session. Without one, open the **HA-MCP integration**
page, open the **⋮** menu of either entry and choose **Download
diagnostics** (the item appears only while the entry is loaded), then attach the
file to your issue. It lists each entry's state and Home Assistant's reason for it
(such as a setup error), whether the server is running, the last startup error, and
the webhook auth mode. It also reports the server
version the component expects and the distribution version read from the installed
server wheel. An unreadable or missing wheel reports no installed version.
The file leaves out secrets such as the webhook ID,
the access token or OAuth credentials, and replaces any that appear in the
startup error or an entry's reason with `**REDACTED**`. It only reports whether an
external URL is set.

**Where the logs are.** The in-process server logs into the normal Home Assistant
log (**Settings → System → Logs**, or `home-assistant.log`), under the
integration's own name: **Enable debug logging** on the HA-MCP integration page
and the integration filter on the Logs page cover the server's own lines as well
as the component's. Its working data
lives in `.ha_mcp/` under your Home Assistant config directory. Custom tools
saved with `ha_manage_custom_tool` are kept there in `saved_tools.json`. To
start with no saved tools, note the file shown as **Saved-tools path** in the
settings panel (`saved_tools.json` unless you changed it), disable the HA-MCP
Server entry, delete that file, then enable the entry again: the running server keeps its tools in memory and
writes them all back on its next save.

**The Configure screen shows only a webhook path.** If Home Assistant cannot
find an external or internal URL, the Configure screen shows the
webhook path on its own (`/api/webhook/<webhook-id>`); prefix it with your Home
Assistant URL. Set your internal/external URLs under **Settings → System →
Network** so the full URL is shown.
