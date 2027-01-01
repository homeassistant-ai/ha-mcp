# FAQ & Troubleshooting

Common questions and solutions for ha-mcp setup.

## General Questions

### Do I need a Claude Pro subscription?

**No.** Claude Desktop works with a free Claude account. The MCP integration is available to all users. Free accounts have usage limits.

You can also use ha-mcp with other AI clients. See the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) for 15+ supported clients.

### Do I need the Home Assistant app (add-on)?

**No.** The app is one installation method. The recommended method is the [HA-MCP integration](#custom-component-ha_mcp_tools)'s in-process server, which runs inside Home Assistant on every installation type. The app also runs inside Home Assistant (Home Assistant OS / Supervised). For advanced setups, Docker and the Python package run a standalone HTTP server.

If you run the app, you don't also need `uvx`: that would start a second, separate instance. HTTP-native clients can connect directly to the server URL. If the client has trouble connecting, use the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) for its connection options.

**Don't run both for the same client.** If you switch to the app, remove any local/stdio entry from your client config. A Claude Desktop server running `uvx --python 3.14 ha-mcp@latest` with `HOMEASSISTANT_URL` / `HOMEASSISTANT_TOKEN` is the local version and bypasses the app entirely. Pointing both at the same Home Assistant can leave the connection stuck until you restart. The app's Claude Desktop config uses `npx mcp-remote` with the app's URL and **no** token.

### What's the difference between ha-mcp and Home Assistant's built-in MCP?

| Feature | Built-in HA MCP | ha-mcp |
|---------|-----------------|--------|
| Tools | Two built-in sets: Device control, and Home Assistant for administrators | 85 comprehensive tools |
| Focus | Controlling, checking and organizing your home | Full system administration |
| Automations | Read, run and trace | Create, edit, debug, trace |
| Dashboards | Energy settings only | Full dashboard management |
| Cameras | No | Screenshot and analysis |

Compared with Home Assistant 2026.12.

Connecting an external client to ha-mcp through Home Assistant’s built-in MCP server (`/api/mcp` or `/api/mcp/<api-id>`) is not supported. The ha-mcp tools listed under **Settings → System → AI** are for Home Assistant conversation agents, including Assist chat and voice.

If you installed the ha-mcp app, use the MCP server URL from the app logs. For the embedded server, copy the connect URL from the **HA-MCP Server** entry’s **Configure** screen. For Docker and other installations, follow the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/).

### How do I open the ha-mcp settings page?

ha-mcp ships a web settings page where you can enable, disable, and pin individual MCP tools, toggle feature flags and advanced (beta) settings, manage automatic backups, and review tool-approval requests. How you open it depends on how ha-mcp runs:

- **Local stdio is deprecated and unsupported.** [Migrate using settings export/import](https://homeassistant-ai.github.io/ha-mcp/setup/#migrate-local-stdio).
- **Existing deprecated Python Local stdio install (`uvx ha-mcp`):** a localhost settings server starts automatically next to the MCP process. The easiest way to find the URL is to **ask the AI** something like *"how do I open the ha-mcp settings page?"*: `ha_get_overview`'s response includes the URL. You can also read it from `~/.ha-mcp/ui.url` (Windows: `%USERPROFILE%\.ha-mcp\ui.url`). The URL is bound to `127.0.0.1` only. A random secret path protects it; ha-mcp generates the path on first launch and reuses it afterwards, so the URL stays stable. To rotate it, stop the sidecar with the **Permanently disable settings server** button at the bottom of the settings page's Server tab. Then delete **both** `~/.ha-mcp/ui.state` and `~/.ha-mcp/ui.url`, and remove the `~/.ha-mcp/settings_ui_disabled` sentinel that the button writes, so the next launch starts the server again. Deleting `ui.state` alone is not enough: the next startup re-seeds it from a surviving `ui.url` and serves the same secret path. The sidecar also outlives the client that started it, so quitting your client does not stop it.
- **Docker as a stdio server (`docker run --rm -i …` in a client config):** the settings server starts inside the container, bound to the container's own `127.0.0.1`, and writes its URL into the `ha-mcp-data` volume, so it is not reachable from your machine. Run ha-mcp as an HTTP server instead (the `ha-mcp-web` / Docker bullet below) to use the settings page.
- **HA Custom Component (in-process server):** open the admin-only **HA-MCP** panel in the Home Assistant sidebar. It serves the settings page through Home Assistant itself, so you need no URL or secret.
- **HA App:** the easiest way is the **"Open Web UI"** button on the app page (served over Home Assistant ingress, no secret needed). For direct access outside the HA UI **on your trusted LAN**, the page lives behind the app's secret path: `http://<home-assistant-ip>:9583/<secret-path>/settings`. That URL is plain HTTP, so it carries the secret path in cleartext. Don't use it across an untrusted network. Reach it remotely through ingress or an HTTPS reverse proxy instead (see the Remote bullet below). Find `<secret-path>` in the app's **Configuration** tab ("Secret path override") or in `/data/secret_path.txt`. The app rejects the bare `:9583/settings` without the secret path for non-ingress callers.
- **`ha-mcp-web` / Docker (HTTP):** append `/settings` to your MCP secret-path URL. The default `MCP_SECRET_PATH` is `/mcp`, so the page is at `http://<host>:8086/mcp/settings`; if you set a custom secret path, use that instead (e.g. `http://<host>:8086/private_xxx/settings`).
- **Remote (Cloudflare Tunnel / reverse proxy):** same as Docker/HTTP. The page sits under your secret path wherever the MCP endpoint is reachable, e.g. `https://<your-host>/<secret-path>/settings`.

Tool enable/disable and most server-wide feature flags apply on the next MCP-server restart, after which your client needs its tool list refreshed. Entity Visibility edits and the Tool Security Policies switch apply on the next call, and tool-approval decisions apply immediately. To stop the stdio sidecar entirely, click the "Permanently disable settings server" button on the page, set `HA_MCP_DISABLE_SETTINGS_UI=1` in your MCP client config, or create an empty `~/.ha-mcp/settings_ui_disabled` file.

### My settings reset every time I re-create the Docker container

ha-mcp stores its tool configuration, feature flags, backup settings and OAuth client registrations under `~/.ha-mcp`, which is `/home/mcpuser/.ha-mcp` inside the container. That directory lives in the container's writable layer, so it disappears whenever the container is replaced (`docker rm`, `docker compose down`, pulling a new image, or any `--rm` run). Mount a volume there to keep it:

```bash
docker run -d --name ha-mcp -p 8086:8086 \
  -v ha-mcp-data:/home/mcpuser/.ha-mcp \
  -e HOMEASSISTANT_URL=http://homeassistant.local:8123 \
  -e HOMEASSISTANT_TOKEN=your_token \
  ghcr.io/homeassistant-ai/ha-mcp:latest ha-mcp-web
```

Or in compose:

```yaml
services:
  ha-mcp:
    volumes:
      - ha-mcp-data:/home/mcpuser/.ha-mcp

volumes:
  ha-mcp-data:
    name: ha-mcp-data
```

Keep the `name:` line. Without it, Compose creates `<project>_ha-mcp-data` instead, which is not the volume that the `docker run` command above or the `docker volume rm` below refer to.

A volume mount stays writable even with `read_only: true`, so keep it when you harden the container. Without it, ha-mcp can't write to `~/.ha-mcp` under a read-only root filesystem and falls back to a temporary directory that is wiped on every restart. To store the data elsewhere, mount your own path and set `HA_MCP_CONFIG_DIR` to it. This does not apply to the HA app or the custom component: both save to Home Assistant's own storage automatically.

Whatever you mount must be writable by the UID the container runs as. A named volume is initialised as UID 999 (the image's `mcpuser`) and needs nothing more. A host bind mount needs `chown 999:999` first. If you run with `--user` to override the UID, chown the mounted directory to that UID instead: a named volume stays owned by 999, and the overridden user can't write to it. If ha-mcp still can't save its data, it says so at startup. Look for *"Cannot write ha-mcp data to ... data will NOT persist across restarts"* in `docker logs ha-mcp`. A volume created by an older image can be left owned by root. Do not delete the volume: that would destroy your settings, backups, and OAuth client registrations. Fix the ownership in place instead:

```bash
docker run --rm -v ha-mcp-data:/data alpine chown -R 999:999 /data
```

Only if that fails and you accept losing the stored data, `docker volume rm ha-mcp-data` lets the current image recreate it from scratch. Back the volume up first.

---

## Troubleshooting

### `ha-mcp-sse` is gone / my SSE config stopped connecting

The legacy `ha-mcp-sse` entry point (deprecated HTTP+SSE transport on port 8087)
was removed. The MCP specification deprecated the HTTP+SSE transport. Switch to
`ha-mcp-web`, which serves Streamable HTTP at `/mcp` on port 8086, and update any
SSE-style client config to match (Gemini CLI users: use the `httpUrl` key, not
`url`). An SSE / `--transport sse` client config pointed at `ha-mcp-web` returns
`405` and won't connect.

### OAuth stopped working after upgrading to v7.0.0

v7.0.0 removed the Home Assistant URL field from the OAuth consent form to fix security vulnerabilities (SSRF and XSS). Set `HOMEASSISTANT_URL` as a server-side environment variable before starting ha-mcp.

```bash
# Docker
docker run -d -p 8086:8086 \
  -v ha-mcp-data:/home/mcpuser/.ha-mcp \
  -e HOMEASSISTANT_URL=https://your-ha-instance.example.com \
  -e MCP_BASE_URL=https://your-mcp-server.example.com \
  ghcr.io/homeassistant-ai/ha-mcp:latest ha-mcp-oauth

# uvx
HOMEASSISTANT_URL=https://your-ha-instance.example.com \
MCP_BASE_URL=https://your-mcp-server.example.com \
uvx --python 3.14 --from=ha-mcp@latest ha-mcp-oauth
```

The consent form now accepts only the token. See the [OAuth migration guide](OAUTH.md#migrating-from-v6x) for instructions.

### Claude.ai says "Couldn't reach the MCP server"

**This is normal.** Claude.ai shows this error during its initial connection handshake, but the server connects successfully afterward. To check that you are connected:

1. Look for a **"Configure"** button on the connector and click it
2. If tools are listed, you are connected and ready to go

The easiest check is to start a new conversation and ask Claude if it can see your Home Assistant through the MCP connection. Successful requests (HTTP 200) in your server logs after the initial error also confirm that the connection works.

This is a known Claude.ai behavior that affects all MCP servers, not just ha-mcp.

**If it really won't connect** (not just the short-lived handshake error above): Claude.ai connects from Anthropic's servers, so the MCP URL must be reachable from the public internet, not just your LAN. A URL that works in Claude Code or a local browser can still be unreachable for Claude.ai web. Open the URL on your **phone with Wi-Fi off** (cellular): if it doesn't load there, it isn't publicly reachable (DNS / port-forward / TLS / reverse-proxy) and Claude.ai can't reach it either. Also check whether the connector shows a **Connect** button: if it does, click it (and, with OAuth enabled, **Allow** on the consent page). Adding the connector does not always complete the connection.

### Claude.ai connects from my browser but the connector fails — ports, firewalls, timeouts

Hosted Claude surfaces (claude.ai, Claude Desktop connectors) reach your server from *Anthropic's backend*, not from your browser. Three rules apply, and no server-side setting can work around them:

- **Port `443` only.** The connector URL must use standard HTTPS with no explicit port. Anthropic's backend only connects on 443, so `https://ha.example.com:8123/...` is unreachable from a hosted connector even though it loads fine in your own browser and passes an external HTTP check. Put a reverse proxy, tunnel, or 443 port-forward in front and keep Home Assistant on 8123 internally, then paste the port-less URL. To check, open just the base address (e.g. `https://ha.example.com`, without the `/api/webhook/...` secret path) in a browser. It should show your HA login page.
- **Allowlist Anthropic's egress range.** Backend traffic comes from `160.79.104.0/21`. A WAF, geo-block, or bot filter covering that range (Cloudflare's AI-crawler rules included) breaks registration, token exchange, and the post-OAuth handshake even though your browser works fine. See [Anthropic's IP ranges](https://platform.claude.com/docs/en/api/ip-addresses) and the Cloudflare entry below.
- **Answer fast.** Claude waits at most 10 seconds for discovery, registration, and token responses (30 for refresh), per [Anthropic's connector authentication documentation](https://claude.com/docs/connectors/building/authentication). Slow reverse proxies or cold paths cause intermittent connection failures.

**Tailscale Funnel: use port `443`.** Funnel can also serve on the alternate HTTPS ports it offers (`8443`, `10000`), but Claude.ai's connector backend does not reliably reach non-standard ports: the connection fails identically in every auth mode, and no request from Anthropic's range (`160.79.104.0/21`) ever reaches the server, so nothing appears in any log. Use standard port `443` instead, where the same setup connects on the first try. The official Tailscale app's built-in **"Share Home Assistant with Serve or Funnel"** option already exposes Home Assistant on `443`, so use that hostname in the connector URL (same webhook path). See [#2080](https://github.com/homeassistant-ai/ha-mcp/issues/2080).

### "Terminating session: None" in server logs

**This is normal.** ha-mcp runs in stateless HTTP mode: each request creates and discards a temporary session. The `Terminating session: None` log message is the MCP SDK reporting this routine cleanup. The connection stays active.

### Cloudflare: LLM can't connect ("Block AI training bots")

If you use Cloudflare and your LLM client can't connect to the MCP server, but the URL works in your browser, Cloudflare's **"Block AI training bots"** setting is almost certainly the cause. This is the most common connection issue for Cloudflare users.

To disable it:

1. Log in to [Cloudflare](https://dash.cloudflare.com)
2. In the left sidebar, click **Domains**, then click **Overview**
3. Click the domain you use to connect to Home Assistant
4. On the right side of the page, find **"Control AI Crawlers"**
5. Under **"Block AI training bots"**, open the dropdown
6. Select **"do not block (allow crawlers)"**

![Cloudflare AI Crawlers Setting](https://homeassistant-ai.github.io/ha-mcp/images/cloudflare-ai-crawlers-setting.jpg)

See [#783](https://github.com/homeassistant-ai/ha-mcp/issues/783) for more details.

**Also check geo / country blocking.** This applies to Cloudflare (WAF custom rules) and to any other reverse proxy (NGINX, Traefik, Zoraxy, etc.). Most AI/LLM services connect from US-based cloud infrastructure, so if you block US IP addresses (or only allow your own country), your client cannot connect even with AI-bot blocking disabled. Allow your AI provider's IP ranges. Claude.ai connects from Anthropic's network, `160.79.104.0/21` (see [Anthropic's IP ranges](https://platform.claude.com/docs/en/api/ip-addresses)). Your proxy's access logs will show the blocked attempts.

### macOS: "All connection attempts failed" to local Home Assistant

If ha-mcp on macOS cannot reach your local Home Assistant (`192.168.x.x`, `10.x.x.x`, etc.), check the common causes below. See [#867](https://github.com/homeassistant-ai/ha-mcp/issues/867) (Local Network Privacy), [#630](https://github.com/homeassistant-ai/ha-mcp/issues/630) (env vars not reaching ha-mcp), and [#773](https://github.com/homeassistant-ai/ha-mcp/issues/773) (Python version/read-only filesystem) for related reports.

**1. macOS Local Network Privacy (Sequoia 15+)**

macOS Sequoia silently blocks subprocess connections to local network IPs. Claude Desktop spawns `uvx` as a child process, and macOS may block its outbound LAN connections without showing a permission dialog.

- Check **System Settings → Privacy & Security → Local Network** for Claude Desktop
- If Claude Desktop is not listed, restart it to trigger the permission prompt

**Workaround (SSH tunnel to localhost):**

macOS does not restrict connections to `localhost`, so an SSH port forward avoids the restriction:

```bash
ssh -N -L 8123:localhost:8123 user@your-ha-server-ip
```

Then set `HOMEASSISTANT_URL` to `http://localhost:8123` in your config.

**2. Firewall software (Little Snitch, Lulu, etc.)**

Third-party firewalls may stop `python` or `node` processes that Claude Desktop starts from making network connections. Check your firewall rules and allow connections for these processes. See [#780](https://github.com/homeassistant-ai/ha-mcp/issues/780) for an example resolution.

**3. http:// vs https://**

Home Assistant running in container mode (Docker, K3s) uses HTTP by default. Using `https://` causes a TLS handshake error. Use `http://` unless you have explicitly configured SSL/TLS or a reverse proxy.

**4. Python version too old**

ha-mcp requires Python 3.14+. If you are on Python 3.13 or older, `uvx` installs an outdated version of ha-mcp that may have known bugs (including read-only filesystem errors). Upgrade Python:

```bash
brew install python@3.14
```

Then force a refresh:

```bash
uvx --python 3.14 --refresh --from ha-mcp@latest ha-mcp-web
```

### SSL certificate errors (self-signed certificates)

If your Home Assistant uses HTTPS with a self-signed certificate or custom CA, you may see SSL verification errors.

**Docker solution:**

1. Create a combined CA bundle:
   ```bash
   cat $(python3 -m certifi) /path/to/your-ca.crt > combined-ca-bundle.crt
   ```

2. In the standalone Docker command from the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/), add `-v /absolute/path/to/combined-ca-bundle.crt:/certs/ca-bundle.crt:ro` and `-e SSL_CERT_FILE=/certs/ca-bundle.crt` before the image name.

### mcp-proxy fails with `ImportError: cannot import name 'request_ctx'`

Switch to [`mcp-remote`](https://github.com/punkpeye/mcp-remote#usage) (requires Node.js 20.18.1 or newer for `npx`, plus `--allow-http` for a trusted LAN `http://` URL). We no longer recommend `mcp-proxy` for connecting to ha-mcp.

The [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) generates an `mcp-remote` configuration for Claude Desktop and other stdio-only clients. Replace your old server entry with the generated configuration, keep your connect URL, and fully restart the client.

### uvx fails with `invalid peer certificate: UnknownIssuer`

If `uvx` can't download ha-mcp and the log shows a certificate error fetching from PyPI, the failure is in `uv`'s package download. It never reaches Home Assistant:

```text
Failed to fetch: https://pypi.org/simple/ha-mcp/
  invalid peer certificate: UnknownIssuer
```

In Claude Desktop, the server often connects briefly and then shows "transport closed unexpectedly": `uvx` exits when it can't fetch the package.

**Cause:** `uv` (which backs `uvx`) ships its own bundled root-certificate store and ignores the operating-system certificate store by default. If anything on your machine intercepts HTTPS, such as a corporate proxy, Zscaler, or antivirus with HTTPS/SSL scanning (Kaspersky, ESET, Bitdefender, etc.), it presents a certificate chained to a root your OS trusts but `uv`'s bundled store does not. `uv` then reports `UnknownIssuer`. This is most common on Windows.

**Fix:** follow the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) steps for uvx (Python). Set the Home Assistant URL and token in the same terminal, then start the server with `uvx --native-tls --python 3.14 --from ha-mcp@latest ha-mcp-web`. See [#1506](https://github.com/homeassistant-ai/ha-mcp/issues/1506).

Connecting to the HA app through `npx mcp-remote` instead? Node.js also ignores the operating-system certificate store by default. Set `NODE_EXTRA_CA_CERTS` in that config's `env` block to the path of the intercepting proxy's root certificate (a `.pem` file), as described in [mcp-remote's VPN certificate notes](https://github.com/punkpeye/mcp-remote#vpn-certs).

### Windows: pywin32 installation fails

If you see `Failed to install: pywin32` or `os error 32` ("file is used by another process") when starting ha-mcp on Windows, two upstream bugs cause it:

1. The MCP Python SDK requires `pywin32` on Windows even though server-only users don't need it ([python-sdk#2233](https://github.com/modelcontextprotocol/python-sdk/issues/2233))
2. `uv` has a known issue installing `pywin32` on Windows ([uv#17679](https://github.com/astral-sh/uv/issues/17679))

**Workaround:** Choose Docker in the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) and connect your client to its HTTP URL.

See [#672](https://github.com/homeassistant-ai/ha-mcp/issues/672) for details.

### "uvx not found" error

After installing uv, **restart your terminal** (or Claude Desktop) for the PATH changes to take effect.

**Mac:**
```bash
# Reload shell or restart terminal
source ~/.zshrc
# Or verify with full path
~/.local/bin/uvx --version
```

**Windows:**
```powershell
# Restart PowerShell/cmd after installing uv
# Or use full path
%USERPROFILE%\.local\bin\uvx.exe --version
```

**Claude Desktop note:** Claude Desktop does **not** inherit your shell's PATH. If `uvx` is not found even after restarting, use the absolute path in your config instead of `uvx`. Find it with `which uvx` (macOS/Linux) or `where uvx` / `Get-Command uvx` (Windows PowerShell), then set `"command": "/Users/<you>/.local/bin/uvx"` or the equivalent Windows path.

### MCP server not showing in Claude Desktop

1. **Restart Claude completely** - Use Cmd+Q (Mac) or Alt+F4 (Windows), not just close the window
2. **Check config file location:**
   - Mac: `~/Library/Application Support/Claude/claude_desktop_config.json`
   - Windows (traditional installer): `%APPDATA%\Claude\claude_desktop_config.json`
   - Windows (Microsoft Store): path varies by package; see the [Windows setup guide](https://homeassistant-ai.github.io/ha-mcp/guide-windows) for a detection snippet
3. **Verify JSON syntax** - No trailing commas, proper quotes
4. **Check the MCP icon** - Bottom left of Claude Desktop shows connected servers

### "Token invalid" or authentication errors

1. **Generate a new token:**
   - Home Assistant → Click your username (bottom left)
   - Security tab → Long-lived access tokens
   - Create Token → Copy immediately (shown only once)
2. **Check token format** - Don't wrap the token in quotes in your config
3. **Token expiration** - Tokens don't expire by default, but can be revoked
4. **Use an administrator's token** - non-admin tokens are not officially
   supported but still work, with limitations. With a non-admin user's token,
   ha-mcp logs a warning (at startup, or on the first admin-only request in
   OAuth mode). Admin-only operations fail with
   `AUTH_INSUFFICIENT_PERMISSIONS`. ha-mcp keeps them from getting the
   ha-mcp host IP-banned: Home Assistant answers an admin-only REST request
   (automation, script and scene configs, config flows, diagnostics, logs,
   events) from a non-admin with a 401 that its `http.ban` counts as a
   failed login, so ha-mcp refuses those without sending them, and it calls
   services over WebSocket, where a refused admin-only service is not
   counted.

### Claude says it can't see Home Assistant

1. Open Claude Desktop **Settings** (gear icon)
2. Go to the **Developer** tab
3. Check **Local MCP Servers** for any errors
4. If "Home Assistant" is not listed, check your config file syntax
5. Try asking Claude: "Can you list your available tools?"

### Claude Desktop shows the server connected but exposes zero tools

**Fingerprint:** The server shows as connected, and both `initialize` and `tools/list` succeed in `mcp.log` and the per-server log. Yet the model sees no tools, and no error appears in the UI or the logs.

**Fix:** Check the server's key in `claude_desktop_config.json` for parentheses and remove them. For example, renaming the key from `"Home Assistant (ha-mcp)"` to `"HASS ha-mcp"` (same URL, everything else unchanged) makes the full tool catalog reappear after a restart. Spaces in the key are fine; parentheses are the characters observed to trigger the drop. If in doubt, keep the key to letters, digits, spaces, `_`, and `-`.

**Why:** The Anthropic API requires every tool name to match `^[a-zA-Z0-9_-]{1,64}$` ([tool-definition docs](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools)), and Claude Desktop appears to derive each exposed tool's namespaced name from the `mcpServers` key. Spaces in a key are fine (the reporter confirmed spaces work), but a key with `(` or `)` leaves the derived names outside that grammar, so the client discards the affected tools before it ever calls the API – which is why the drop leaves no trace in the logs. (Claude Desktop's exact key-to-name handling is not publicly documented; this explanation is inferred from the reporter's bidirectional repro – same URL, only the key changes – together with the published name constraint.)

None of the shipped example configs use parentheses in the key, so a default setup never hits this. Only a hand-written key like `Home Assistant (ha-mcp)` triggers it. This is a Claude Desktop client behavior, not a ha-mcp problem: ha-mcp's own tool names are all valid `snake_case`. See [#1743](https://github.com/homeassistant-ai/ha-mcp/issues/1743).

### Can't connect remotely? Try the Webhook Proxy app

Using the [HA-MCP custom component](#custom-component-ha_mcp_tools)'s in-process server? Remote access is built in: its webhook connect URL already works through Nabu Casa or any reverse proxy pointed at Home Assistant, so you don't need the Webhook Proxy app. The rest of this answer applies to the app, Docker, and pip installs.

If you have trouble setting up remote access (TLS errors, Cloudflare configuration issues, or port forwarding problems), the **Webhook Proxy app** may be a simpler alternative.

The Webhook Proxy needs no dedicated tunnel to port 9583. It routes MCP traffic through Home Assistant's main port (8123) via a webhook. If you already have **Nabu Casa** or any reverse proxy pointing at your HA instance, this can be the easiest remote setup.

1. Install the **MCP Server app** and the **Webhook Proxy app** from **Settings > Apps > Install app**
2. Start the webhook proxy and restart Home Assistant when prompted
3. Copy the webhook URL from the app logs
4. Use that URL in your MCP client configuration

See [#784](https://github.com/homeassistant-ai/ha-mcp/issues/784) for an example where this resolved a TLS connection issue.

### Webhook Proxy: securing the URL

By default the Webhook Proxy app registers an **unauthenticated** webhook endpoint. The webhook URL itself is the shared secret. Anyone with the full URL can reach your MCP server, which gives powerful control over Home Assistant. Treat the URL like a password.

**Don't share the URL**

- Don't paste it into screenshots, log paste-bins, public configs, or chat transcripts.
- Mask the part after `/api/webhook/` if you have to share anything.
- Anyone with the full URL can call your MCP tools.

**Rotating the URL if it leaks**

1. Stop the Webhook Proxy app.
2. Delete `/data/webhook_id.txt` from the app's filesystem (e.g. via SSH/Terminal app).
3. Start the app. A new webhook ID and URL are generated on first launch.
4. Copy the new URL from the app logs into your MCP client(s). The old URL stops working immediately.

**Reinstalling the app also changes the URL.** Uninstalling wipes the app's `/data` (where `webhook_id.txt` lives), so the next start generates a fresh webhook ID and overwrites `/config/.mcp_proxy_config.json` with it. Afterwards, update your MCP client with the new URL, and re-add the Claude.ai connector with it.

**Optional: Enable OAuth (Beta)**

For a real auth layer on top of the URL secret, the Webhook Proxy app (v1.1.0 and later) ships an optional OAuth 2.1 mode. Toggle **Show unused optional configuration options**, turn **Enable OAuth (Beta)** on, set **OAuth Mode** to `legacy` if you want the Client ID + Secret flow described here (a first-time enable with the mode left unset defaults to `ha_auth`, which generates no credentials), leave Client ID and Client Secret blank, and restart the app. Legacy mode also needs a **full Home Assistant restart** (a Repair prompts you). Restarting only the app is not enough. `ha_auth` needs no Home Assistant restart. In legacy mode the app generates a strong Client ID and Client Secret on first start, persists them at `/data/oauth_creds.json`, and prints them in the app log.

That is the app's `legacy` OAuth mode. Webhook Proxy 3.x defaults a first-time enable to `ha_auth` instead: you sign in with your Home Assistant account and no Client ID or Secret exists. In Claude.ai's connector form, `ha_auth` is **Sign in now** or **Sign in when needed** + **Use Claude's published identity** (both auto-detected); for `legacy`, choose **Use your own OAuth client** and paste the Client ID and Client Secret from the app log. Click **Add**, then the connector's **Connect** button if it shows one. Claude.ai handles the rest of the OAuth handshake. When the toggle is off, the webhook URL behaves exactly as before with no auth check.

**OAuth flow end-to-end**

1. Claude.ai redirects your browser to `https://<host>/authorize?...` with PKCE parameters.
2. The app serves a consent page showing the redirect destination. Check that it is Claude.ai's callback URL.
3. Click **Allow**. The app issues a one-time auth code and redirects back to Claude.ai.
4. Claude.ai exchanges the code at `https://<host>/token` using your Client ID + Client Secret + the PKCE verifier. The app returns a 1-hour access token and a 30-day refresh token, both HMAC-signed.
5. From then on Claude.ai sends every MCP request with `Authorization: Bearer <token>`; expired access tokens are refreshed automatically.

**The Client Secret is the real security boundary**

The `/authorize` consent page is reachable without being logged into Home Assistant or Nabu Casa. That is how OAuth works (the consent page must be reachable from the OAuth client's browser session). An attacker who clicks "Allow" on a phishing authorize URL still gets nothing useful: the resulting auth code is bound to PKCE and useless without your **OAuth Client Secret** at the token endpoint. The Client Secret is the real gate, not the consent page.

**Treat the Client Secret like a password.** Don't paste it into screenshots, support threads, or public configs. Rotate it immediately if you suspect it has leaked, or if you want a clean slate after sharing logs for debugging. After rotation, any tokens issued under the old credentials stop refreshing, and the client must redo OAuth.

**Rotating OAuth credentials**

- **From the app UI (recommended):** turn on **Regenerate OAuth Credentials on Next Start**, save, restart the app. The app wipes the stored credentials, generates fresh ones, prints them in the log, and auto-clears the regenerate toggle. Update your MCP client to match. This takes ~30 seconds.
- **Custom values:** type new strings into the Client ID and Client Secret fields and restart. Your values override the stored file.
- **Filesystem:** stop the app, delete `/data/oauth_creds.json`, start the app. Equivalent to the UI option but requires SSH/Terminal access.

**Getting "Invalid client id", or OAuth/credential changes not taking effect**

This applies to `legacy` mode (`ha_auth` needs only an app restart). Legacy mode's OAuth provider views are bound into Home Assistant's HTTP layer when the integration first loads, and HA can't re-register or drop them on a config reload (the webhook endpoint itself re-registers on reload; only the OAuth views do not). So switching legacy mode on/off, regenerating its credentials, or reinstalling the app in legacy mode only takes effect after a **full Home Assistant restart** (Settings → System → Restart). Reloading the integration or restarting the app is not enough. After restarting, delete and re-add the Claude.ai connector with the current URL (and current Client ID/Secret, if OAuth is on).

Beta status: the OAuth flow is built against the MCP 2025-06-18 spec and tested with Claude.ai. OAuth support in other clients may vary. Report issues on GitHub.

### ChatGPT behind a firewall? Try the community OpenAI Tunnel integration

ChatGPT connectors require a URL reachable from the public internet. If your Home Assistant sits behind a firewall or CGNAT and you don't want to expose it, the community-maintained [OpenAI Tunnel for HA-MCP](https://github.com/norpol/hass-codex-tunnel-mcp) integration by [@norpol](https://github.com/norpol) is an outbound-only alternative:

- It downloads, verifies, and supervises OpenAI's [`tunnel-client`](https://github.com/openai/tunnel-client) as a Home Assistant subprocess (installed as a Marketplace custom repository; Linux `amd64`/`aarch64` on HA OS / Supervised initially).
- The client connects your MCP server URL to an OpenAI-hosted tunnel, so ChatGPT, Codex, and other OpenAI products can reach it with no port forwarding, reverse proxy, or public URL.
- Create a tunnel on the [Tunnels page](https://platform.openai.com/settings/organization/tunnels) and a runtime API key with **Tunnels Read** and **Tunnels Use** permissions on the [API keys page](https://platform.openai.com/settings/organization/api-keys), point the integration at your local ha-mcp URL, and add the ChatGPT connector using the same tunnel ID.

See the [integration's README](https://github.com/norpol/hass-codex-tunnel-mcp#readme) for full setup and [#1811](https://github.com/homeassistant-ai/ha-mcp/issues/1811) for background. This is a third-party project: report tunnel issues on its tracker, not here.

### Server works but responses are slow

1. **First request is slow** - `uvx` downloads packages on first run
2. **Subsequent requests** - Should be faster (packages cached)
3. **Alternative** - Use Docker for consistent performance

### Claude Desktop: a write tool hangs for 4 minutes, reads work fine

This is a Claude Desktop bug, not an ha-mcp bug. It affects tools served by
MCP servers Claude Desktop runs locally: anything in
`claude_desktop_config.json` (a direct stdio server or any stdio-to-HTTP
bridge), Desktop Extensions, and
Desktop's own Filesystem connector. claude.ai custom connectors and Claude Code
are not affected.

With a tool set to **Needs approval**, Desktop shows the approval dialog while
the model is still generating the call's arguments. Clicking **Allow once**
before generation finishes silently drops the call: it never reaches the bridge
or the server, and Desktop reports "No result received … after waiting 4
minutes". The longer the arguments, the wider the window, which is why
dashboard, automation, script and helper writes hit it most. A dropped call
never reached Home Assistant, but the same 4-minute timeout can also hide a
call that did land and lost only its result, so read the target back before
repeating a write that is not idempotent. Tracked upstream as
[anthropics/claude-code#92014](https://github.com/anthropics/claude-code/issues/92014)
(a second Desktop bug,
[#80012](https://github.com/anthropics/claude-code/issues/80012), drops
in-flight calls when several conversations share one local server). Our
thread: [#2367](https://github.com/homeassistant-ai/ha-mcp/issues/2367).

Any one of these workarounds helps:

1. **Wait a few seconds before clicking Allow once**, longer for large
   dashboard writes. Desktop gives no "generation finished" signal, so this
   is timing-based.
2. **Set the ha-mcp write tools to Always allow**: choose **Allow always**
   when Desktop asks to approve one of them, or set it in the server's tool
   permissions in Desktop's connector settings.
3. **Keep manual approval, but in ha-mcp instead of Desktop**: set the tools to
   Always allow in Desktop and enable **Tool Security Policies** with a
   require-approval rule on the write tools. The call is dispatched
   immediately, so the race never happens, and you approve it in the Tool
   Security Policies tab of the settings UI.
4. Use a claude.ai custom connector or Claude Code instead of a Desktop local
   server.

Related: Claude Desktop 2.110.0 rejects omitted optional parameters
("expected nonoptional, received undefined"). Update Claude Desktop to
2.2553.0 or later, which fixes it; if you cannot update, see
[#2472](https://github.com/homeassistant-ai/ha-mcp/issues/2472) for the
downgrade workaround.

#### HTTP transport diagnostics

If the hang does not match the above, for HTTP connections (including a local
stdio-to-HTTP bridge) **Server Settings → Diagnostics** offers two
independent experiments. Both default to **off** and require a server restart:

- **HTTP transport diagnostics** (`HAMCP_HTTP_TRANSPORT_DIAGNOSTICS=true`):
  logs request/response byte counts, elapsed time, body completion, observed
  disconnects and exception types at INFO level. Each request gets a server-generated
  trace identifier. No bodies, credentials, secret paths or client request IDs
  are logged. The toggle automatically enables INFO for this diagnostic logger,
  including when Home Assistant defaults to WARNING, and restores the previous
  level when the HTTP app stops. Other loggers are unchanged. Explicit Home
  Assistant overrides for the in-process server's logger
  (`custom_components.ha_mcp_tools._bundled.ha_mcp.http_transport`) and logging
  filters still apply.
- **JSON responses instead of streaming** (`HAMCP_HTTP_JSON_RESPONSE=true`):
  asks FastMCP to return a single JSON response instead of an SSE stream.
  This affects all HTTP clients connected to that server and removes streamed
  notifications from those responses: progress, and the notice that makes some
  clients refresh an outdated tool list. Tool results are unchanged.

Diagnostics can help distinguish an incomplete upload from an incomplete
response. `response_complete=True` means the ASGI server accepted the final
body event; it does **not** prove the client received or processed the result.
These options are experiments, not a confirmed fix for Claude Desktop hangs.
They do not affect a direct stdio server or require a custom component update.
Turn them off and restart to restore the previous HTTP behavior, including any
existing FastMCP JSON-response configuration.

### Tools are missing or using old version

If you're seeing fewer tools than expected or outdated behavior, `uvx` may be using a cached old version.

**Solution:**

```bash
# Clear the uv cache
uv cache clean

# Force refresh to latest version
uvx --python 3.14 --refresh --from ha-mcp@latest ha-mcp-web
```

**Verify the version:**
```bash
uvx --python 3.14 ha-mcp@latest --version
```

The version should match the [latest release](https://github.com/homeassistant-ai/ha-mcp/releases/latest). If you see a much older version, the cache needs clearing.

### A tool rejects as unknown a parameter your client's tool list shows (stale tool list)

An AI client stores the server's tool list and usually keeps using it until the connection is refreshed. After an update renames a tool parameter, the client still offers the old name. Where the change is a plain rename, ha-mcp still serves the call and adds a warning to the result saying the tool list is stale: 9.1.0 renamed `identifier` to `entity_id` on the automation tools, and releases after 9.1.0 accept `identifier` this way. Otherwise the tool rejects the old name with `VALIDATION_FAILED` and `unknown parameter`, listing the current names under `Valid parameters`. Newly enabled tools stay missing for the same reason. Restarting ha-mcp or Home Assistant does not refresh the client.

**Solution:** refresh the connection in the client, then start a new conversation:

- Claude Desktop custom connector: disconnect and reconnect it. Claude Desktop does not refetch the list on its own, not even for a new conversation ([anthropics/claude-ai-mcp#1182](https://github.com/anthropics/claude-ai-mcp/issues/1182)).
- claude.ai custom connector: use **Refresh tools list** in the connector's settings. A conversation that is already open keeps its old list, so start a new one.
- A server in `claude_desktop_config.json`: quit and reopen Claude Desktop.
- Claude Code: run `/mcp` and reconnect the server. Current versions also refresh on their own after a call that uses a removed or renamed tool or parameter.
- VS Code: run **Developer: Reload Window**. **MCP: Reset Cached Tools** alone is not enough.
- ChatGPT: see the next entry.

The reverse happens when an update adds a parameter: a client with the older list rejects it before the call is sent. For `BestPracticeKey` that reads, for example, `Additional properties are not allowed ('BestPracticeKey' was unexpected)`, while ha-mcp answers `BPS_ACKNOWLEDGMENT_REQUIRED` without it. The steps above apply. Strict best-practices mode is an optional safety feature: if your AI client cannot work with it, turn it off in the ha-mcp settings, or untick only the affected tool under it.

### ChatGPT doesn't show new or newly enabled tools (stale tool list)

ChatGPT (web, including Codex Work Mode) caches a connector's tool list and keeps serving it until the connector is refreshed. Enabling new tools on the server, updating ha-mcp, or restarting it does not change what ChatGPT has stored. Newly enabled tools (for example the beta filesystem/YAML tools) never appear in ChatGPT's tool list, even though the server logs show them registered, and other tools on the stale connection may fail with MCP internal errors. After an ha-mcp update that renames a tool parameter, ChatGPT keeps calling the tool with the old name and the server rejects it with `VALIDATION_FAILED` and `unknown parameter`.

**Solution:** refresh the connector's tool list. If you enabled tools or changed a setting, restart the ha-mcp server first; the refresh only fetches the tools the server exposes at that moment. The steps are the same for the app and the embedded server (custom component):

1. In ChatGPT, open **Settings**, then the plugin settings.
2. Find your ha-mcp connector and select it.
3. Click **Refresh tools**.
4. Start a new conversation.

If the refresh returns an error, start a new conversation first. ChatGPT then prompts you to reconnect and sign in to the connector again. After that, go back and click **Refresh tools**.

If the old tool list is still there after a refresh, delete the connector on that same screen and create a new one with a **different name**. Re-adding it under the original name is not enough; ChatGPT can keep the cached list across the re-add.

### Antigravity client troubleshooting

- **"EOF" errors:** Use absolute paths for the command, not relative paths.
- **`sending "subscriptions/listen": failed to connect (session ID: ): session not found`:** A bug in Antigravity's built-in MCP client, not a server or config problem: it opens a `subscriptions/listen` stream the server never offered, then misreads the spec-mandated `404 Method not found` reply as a lost session (request sequence in [#2545](https://github.com/homeassistant-ai/ha-mcp/issues/2545); fixed in Go MCP SDK v1.8.0 by [modelcontextprotocol/go-sdk#1193](https://github.com/modelcontextprotocol/go-sdk/pull/1193), which Antigravity has not shipped yet; the same error is reported in [google-antigravity/antigravity-cli#877](https://github.com/google-antigravity/antigravity-cli/issues/877)). Until Antigravity ships a fix, connect through the `mcp-remote` stdio bridge: `"command": "npx", "args": ["-y", "mcp-remote", "<your MCP server URL>"]` (append `"--allow-http"` for a LAN `http://` URL).
- **Connection issues after config changes:** Restart the Agent session in Antigravity after saving any config changes.

### Claude.ai connection issues

Claude.ai connector setup is often unreliable but usually works after a few attempts. Enter the URL, click **Continue**, and keep the settings Claude detected and selected. If authentication is not auto-detected, the connection may not be working: **delete any existing connector and create a new one, then try again**. You can try selecting settings manually, but connections typically only work when the settings are auto-detected, so forcing them manually (including **No sign in**) may not help.

If you installed the embedded HA-MCP server, **restart Home Assistant** after installation so everything registers properly.

If tools stop responding or the connector appears disconnected in Claude.ai:

1. **Restart both Claude.ai and the MCP server.** Refresh the Claude.ai page in your browser and restart the ha-mcp process (or Docker container). Either side can hold stale connection state. An intermittent connect failure is usually a short tunnel/relay problem, so a restart and retry often clears it.
2. A `405 Method Not Allowed` on a `GET` in your ha-mcp logs is **normal** and not the cause of a failed connect. Claude.ai pre-flights with a `GET` and the Streamable HTTP MCP endpoint only accepts `POST` (and `DELETE`), not `GET`, so a `405` shows up even on a successful connection (the log annotates it *NORMAL for most non-SSE connections*).
3. Check that your tunnel (Cloudflare, ngrok, etc.) is still running and the URL has not changed.
4. Open the MCP URL directly in your browser to check that the server is reachable. You should see a response from the server (with OAuth enabled on the webhook proxy, an `Unauthorized` response is expected and correct).
5. **Reachability from Anthropic's servers:** Claude.ai connects from the cloud, not your network. A URL that works in Claude Code or your browser (both on your LAN) can still be unreachable for Claude.ai web. Open the URL on your **phone with Wi-Fi off**; if it doesn't load, it isn't publicly reachable and Claude.ai can't reach it either.
6. **Click *Connect* on the connector.** With OAuth enabled, also click **Allow** on the consent page. Adding the connector alone does not complete the connection.
7. **URL works in your browser but the LLM can't connect?** Your reverse proxy is filtering the AI client. See [Cloudflare: LLM can't connect](#cloudflare-llm-cant-connect-block-ai-training-bots) above (Cloudflare's "Block AI training bots" and geo/country blocking are the usual causes).

### Google Gemini Spark: legacy mode is verified; ha_auth expected

Gemini Spark's custom connected apps are OAuth-only, and they authenticate using a cross-origin redirect URI (a Client ID Metadata Document). Home Assistant core's native OAuth provider only fetches these from 2026.9 onward ([home-assistant/core#176286](https://github.com/home-assistant/core/pull/176286), fixing [#176282](https://github.com/home-assistant/core/issues/176282)); older cores reject Spark's authorization request with **"Invalid redirect URI"**.

The HA-MCP component validates Client ID Metadata Documents itself and hands Home Assistant core an identity it accepts on any core version, so **ha_auth** mode is expected to work with Spark (live verification in progress). **Legacy** mode remains the verified fallback: a self-hosted authorization server with a static Client ID and Client Secret you paste into Spark's Advanced settings. One limitation of the automatic path: registrations without exactly one stable web redirect origin (multiple origins as in Spark, loopback-only callbacks as in CLI clients, or a mix) sign in normally but cannot refresh. The client must re-authorize when the token expires. Most clients do this automatically, but some show it to the user. See the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) and pick **Gemini Spark** for the full walkthrough.

This page will be updated once ha_auth mode is verified end-to-end with Spark.

### Copilot CLI: remote OAuth works with ha_auth; legacy as a fallback

Copilot CLI's remote MCP setup requires an OAuth **Client ID**: its `/mcp add` form won't accept a blank field. It gets one via dynamic client registration, which the component serves in `ha_auth` mode.

Keep **Authentication mode** on `ha_auth`. Copilot CLI registers automatically and signs in with your Home Assistant account. If registration fails: set **Authentication mode** to `legacy`, restart Home Assistant when the repair prompts you, and copy the generated **Client ID** and **Client Secret** from the entry's **Configure** screen into Copilot CLI's required fields.

The legacy fallback is the same self-hosted authorization path used for [Google Gemini Spark](#google-gemini-spark-legacy-mode-is-verified-ha_auth-expected), which can also use it as a fallback.

### Keep ha-mcp-web running in the background

To run the ha-mcp HTTP server detached from the terminal so it survives logout:

```bash
HOMEASSISTANT_URL=http://homeassistant.local:8123 \
HOMEASSISTANT_TOKEN=your_long_lived_token \
nohup uvx --python 3.14 --from ha-mcp@latest ha-mcp-web > /dev/null 2>&1 &
```

Both variables are required: without them ha-mcp-web exits immediately, and because this command sends output to `/dev/null` the error explaining why is discarded with it. Drop them only if they are already exported in that shell.

`nohup` detaches the process from the terminal and redirects output to `/dev/null`. The trailing `&` sends it to the background. For more robust setups (auto-restart on crash, start on boot), use **systemd** or the **Home Assistant app** instead.

### Docker: changing the port requires updating both places

When running ha-mcp-web in Docker, the port is set in *two* independent places and they must match:

- The **second** number in `-p HOST:CONTAINER`: the container-side port Docker listens on
- The `MCP_PORT` environment variable: the port ha-mcp binds inside the container

If these differ, the container starts but requests never reach the server. Example using port 9000:

```bash
docker run -d --name ha-mcp \
  -p 9000:9000 \
  -v ha-mcp-data:/home/mcpuser/.ha-mcp \
  -e HOMEASSISTANT_URL=http://homeassistant.local:8123 \
  -e HOMEASSISTANT_TOKEN=your_token \
  -e MCP_PORT=9000 \
  ghcr.io/homeassistant-ai/ha-mcp:latest \
  ha-mcp-web
```

The first number in `-p` (the host port) can be anything. Only the second number must match `MCP_PORT`.

---

## Custom Component (ha_mcp_tools)

The **HA-MCP integration** (`ha_mcp_tools`) has two config-entry types under one integration: the **File & YAML services entry** (**HA-MCP File & YAML Tools**) adds the privileged file and YAML-configuration services described below, and the **HA-MCP Server** entry runs the full ha-mcp server in-process inside Home Assistant. It is now the recommended way to install ha-mcp and works on every Home Assistant installation type (HAOS, Supervised, Container, Core). The **HA-MCP Server** entry is a complete, standalone install that replaces the app, Docker, and uvx/stdio methods. Run only one ha-mcp server, never two side by side. See the [in-process server guide](in-process-server.md) for the full walkthrough.

### What is the custom component and why do I need it?

Some tools require a companion custom component installed in Home Assistant. Standard HA APIs do not expose file system access, YAML config editing or Assist's device control tools. This component provides them.

**Tools that require the component:**

- `ha_config_set_yaml`: Safely add, replace, or remove top-level YAML keys in configuration.yaml and package files (automatic backup, validation, and config check)
- `ha_config_get_yaml`: Read the YAML fragment under a key, or find which file defines it (the round-trip parse needs `ruamel`, which the component carries and the server does not)
- `ha_list_files`: List files in the allowed directories
- `ha_read_file`: Read files from the allowed paths
- `ha_write_file`: Write files to the allowed directories
- `ha_delete_file`: Delete files from the allowed directories

The allowed directories are not listed here. They differ between read and write, can be extended per install, and each tool's own description carries the current list.

`ha_call_assist` and template helper edit backups and restores also require the component, using either its Server entry or File & YAML Tools entry. The tools listed above return an error with installation instructions if the component is missing.

### How do I install it?

**Using the Marketplace (recommended, Home Assistant 2026.12.1 or newer):** open [this Marketplace repository link](https://my.home-assistant.io/redirect/marketplace_repository/?owner=homeassistant-ai&repository=ha-mcp&category=integration), or open **Settings → Marketplace**, accept its first-run warning, search for **HA-MCP**, and **Install**. HA-MCP is in the default catalog; installing it and receiving updates do not require a GitHub connection or a custom repository.

The current stable Home Assistant release is officially supported, and the [dev channel](dev-channel.md) usually supports the current beta.

After installing, restart Home Assistant. Then open **Settings** > **Devices & Services** > **Add Integration** and search for **HA-MCP**, then pick the entry type: **HA-MCP Server** (the in-process server, the recommended install) or **HA-MCP File & YAML Tools** (the file/YAML services described above).

**Manual install:** Download `ha_mcp_tools.zip` from the [latest release](https://github.com/homeassistant-ai/ha-mcp/releases/latest) and extract it into `custom_components/ha_mcp_tools/` in your HA config directory. Don't copy the folder from the repository: files it needs are only in the ZIP. The file `manifest.json` must end up directly in `ha_mcp_tools`. Restart Home Assistant, then add the integration as described above.

### Using it next to the app, Docker or another server

Install the component there too. Without it, HA-MCP can do much less. New features are built for the integration, and the reduced replacements used without it are no longer improved. Add its **HA-MCP File & YAML Tools** entry, not **HA-MCP Server**.

When the server runs as the HA-MCP app, `ha_manage_app` reaches another app's web UI through Ingress only with the component: Supervisor opens Ingress sessions for Home Assistant, not for apps. Without it, the call returns the installation hint; an app's own exposed port (`port`) still works.

A server that runs outside Home Assistant (the app, Docker or pip) needs the component of its own release for the tools that use it. After a server update, update HA-MCP in the Marketplace, or for a manual install replace the complete `custom_components/ha_mcp_tools/` directory with the contents of `ha_mcp_tools.zip` from the same release. Then restart Home Assistant; until then those tools return an error that says so. If the error says the component is still starting after a restart, try again within 60 seconds. The in-process server always runs the release its component ships with. See [component compatibility](agents/custom-component.md#compatibility) for details.

### Do I also need to enable feature flags?

Yes. The component is required, but the tools are also gated by feature flags for safety:

| Variable | Enables |
|----------|---------|
| `HAMCP_ENABLE_FILESYSTEM_TOOLS=true` | `ha_list_files`, `ha_read_file`, `ha_write_file`, `ha_delete_file`, `ha_config_get_yaml` |
| `ENABLE_YAML_CONFIG_EDITING=true` | `ha_config_set_yaml` |

`ENABLE_BETA_FEATURES=true` must be on as well, otherwise neither flag has an effect. You can also switch all of them on the settings page. See [Beta Features](beta.md).

The split is deliberate: YAML *reads* sit behind the filesystem flag, and only YAML *edits* need `ENABLE_YAML_CONFIG_EDITING`.

The integration itself is in the Marketplace default catalog: search for **HA-MCP** (no feature flag required). First read and accept the warning in the Marketplace UI; catalog installs and updates do not require a GitHub connection. Home Assistant keeps that acceptance per user, and HA-MCP may connect as a different user than you (the app connects as Supervisor), so after you have read the warning the agent asks you and accepts it for HA-MCP's own user. A GitHub connection is still needed if you choose a custom repository such as the `homeassistant-ai/ha-mcp-integration` distribution mirror. Then add the **HA-MCP File & YAML Tools** entry from **Settings > Devices & Services > Add Integration**.

### The store says "The ha_mcp_tools directory belongs to …" and HA-MCP will not update

Two store records, `homeassistant-ai/ha-mcp` and the distribution mirror
`homeassistant-ai/ha-mcp-integration`, are both marked installed, and both own
`custom_components/ha_mcp_tools`. Older stores allowed a download of the second
one on top of the first (older ha-mcp servers suggested exactly that); the
Marketplace refuses to update either record, and refuses to uninstall one while
any HA-MCP entry exists, disabled ones included.

Open **Settings → System → Repairs**. A current HA-MCP integration shows
**HA-MCP is installed from two store listings**; submitting it keeps
`homeassistant-ai/ha-mcp` and marks the other record as not installed. Nothing
is deleted and your entries stay. Then update HA-MCP from the store as usual.

Without that repair card (an integration older than the one that added it),
either:

1. Delete every HA-MCP entry under **Settings → Devices & services**, uninstall
   the duplicate record in the store, update the kept one, add the entries back
   and restart. A re-added server entry gets a new connect URL unless you
   re-enter the old webhook id and secret path overrides in its Configure
   dialog.
2. Keep the entries: with Core stopped (`ha core stop` in a terminal app), set
   `"installed": false` on the duplicate record in
   `/config/.storage/marketplace.repositories`,
   start Core, then update the kept record.

A mirror install that was never doubled needs none of this: it keeps updating
from the mirror. `ha_manage_hacs` now routes a download of either repository to
the one that is installed.

### Do I need to move from `homeassistant-ai/ha-mcp-integration` to the catalog listing?

**No.** The main repository became the default way to install so that HA-MCP
could be listed in the default catalog. The `homeassistant-ai/ha-mcp-integration`
mirror is still supported: it receives the same releases, and an install from
it keeps updating from it.

Two things to know in the Marketplace:

- The mirror is a custom repository, so its background update checks need a
  connected GitHub account and run every 48 hours. The catalog listing needs no
  GitHub connection and refreshes every six hours.
- The store lists HA-MCP twice, once per repository, and refuses to install the
  second listing over the first ("The ha_mcp_tools directory belongs to …").
  That refusal is expected, because one listing owns an integration.

To move to the catalog listing, use versions on both sides that offer settings
transfer in the **HA-MCP** sidebar panel.

1. As a Home Assistant administrator, open **HA-MCP → Server Settings** and
   select **Download settings JSON**.
   Keep the downloaded JSON private. It includes the credentials used for
   the server's connect URL.
2. Open **Settings → Devices & services** and delete each HA-MCP integration
   entry, including **HA-MCP Server** and **File & YAML Tools** if present.
3. In Marketplace, uninstall the `homeassistant-ai/ha-mcp-integration`
   mirror. Install the catalog listing, `homeassistant-ai/ha-mcp`, and restart
   Home Assistant when prompted.
4. Add the **HA-MCP Server** integration entry. In its sidebar panel, open
   **Server Settings**, choose the JSON under **Settings file to import**, and
   select **Import settings**. If the panel asks you to restart Home Assistant,
   do so to apply the restored settings. Reopen the panel and try an existing
   client with its saved URL.

The backup includes tool states, security policies, entity visibility, server
and feature settings, automatic backup settings, and the File & YAML Tools
allowed directories and extra YAML keys. Backup snapshots stay on the source
instance, and the destination keeps its own **Access** switch.
Import recreates an enabled **File & YAML Tools** entry when needed. If the
source had that entry disabled, add the **File & YAML Tools** entry on the
destination and disable it before importing.
If the source had no tools entry, import into a destination with only the server
entry.
The backup never carries Home Assistant credentials: on a different Home
Assistant instance, setting up the **HA-MCP Server** entry asks for that
instance's administrator token or login. A change of hostname or cloudhook can
change the public URL.
If you use PIN-based approval events, set a decision PIN on the destination
before importing their policy.

### Can I move my settings between the app, Docker, standalone and the in-process server?

Yes. Every HA-MCP settings page has **Server Settings → Download settings
JSON** and **Import settings**: the **HA-MCP** sidebar panel of the in-process
server, the app's page, and the standalone or Docker server's
`/settings` page. A file from any of them imports into any other, for example
from a standalone server into the in-process server.

Tool states, security policies, entity visibility, feature, server and
automatic backup settings saved on the settings page move with the file. A value
set by an environment variable (for example `READ_ONLY_MODE` on a Docker
server) is not in the file: set it on the destination and check it after the
import. In the app, the settings it keeps as app options are read from and
written to its Configuration.

An export from the in-process server records its File & YAML Tools entry. Its
import into another in-process server recreates a missing enabled entry,
restores the permissions into a disabled one when the source's was disabled
(add and disable it on the destination first), and stops if the destination
has an entry the source did not. The app, Docker and standalone servers read
and write the permissions only through an enabled entry: their file carries
none when the source's entry was disabled or missing, and then leaves the
destination's entry as it is. In OAuth mode their settings page cannot reach
the permissions at all and says so; set them in **Configure** for File & YAML
Tools.

The connection (webhook ID, secret path, OAuth credentials) belongs to the
in-process server's entry: only an export from that entry carries it, and only
that entry imports it. Any other server keeps its own connection and says so
after the import. Restart HA-MCP when the import asks for it.

To let your AI assistant move settings for you, turn on **Allow ha_manage_backup
to export and import settings** in the **Backups** tab of each server's settings
page. The assistant can then export from one server with
`ha_manage_backup(scope="settings", action="export")` and import the result on
another with `ha_manage_backup(scope="settings", action="import",
settings_file=...)`. Read Only Mode and Backup Read Only each block the import;
the export stays available. It never moves the connection, keeps the
destination's human-only settings, and changing security policies, entity
visibility or File & YAML Tools permissions also needs **Dev tools security
policy access**. An import can also turn on developer mode, tools and features,
and turn off protections such as secret redaction, SSL verification and the IPv6
allowlist, as the file says, so check your settings after the assistant imports
one.

### Do I still need the app or the webhook proxy if I use the custom component?

**No.** The custom component's **HA-MCP Server** entry runs the whole ha-mcp server inside Home Assistant and is completely independent of the Home Assistant app. For remote access it registers its own built-in Home Assistant webhook, so you do not need the separate Webhook Proxy app either.

The app remains a supported alternative on Home Assistant OS and Supervised, [together with the component](#using-it-next-to-the-app-docker-or-another-server). Pick whichever install you prefer. You never need to run both.

---

## Configuration Options

### Environment Variables

| Variable | Description | Default | Required |
|----------|-------------|---------|----------|
| `HOMEASSISTANT_URL` | Your Home Assistant URL | - | Yes |
| `HOMEASSISTANT_TOKEN` | Long-lived access token from your Home Assistant profile | - | Yes |
| `ENABLE_SNAPSHOT_ACTIONS` | Allow full HA snapshot actions through `ha_manage_backup`; deletion also requires `ENABLE_SNAPSHOT_DELETE`. `false` blocks listing too | `true` | No |
| `BACKUP_READ_ONLY` | Allow backup reads and block manual create, restore, delete and backup settings changes through `ha_manage_backup` | `false` | No |
| `HA_MCP_DISABLE_SETTINGS_UI` | Set to `1` to skip the localhost settings-page sidecar that stdio installs spawn by default ([details](#how-do-i-open-the-ha-mcp-settings-page)) | - | No |

### Several Home Assistant instances at once

Connecting your assistant to more than one Home Assistant? Give each server its own number, so the assistant can tell their tools apart. Set it on the settings page, or with `HAMCP_INSTANCE_IDENTIFIER` as a digit from `0` to `9`. With `0`, for example, `ha_get_overview` becomes `ha0_get_overview`. `PINNED_TOOLS`, `DISABLED_TOOLS` and saved tool settings keep the plain `ha_*` names; a numbered name is accepted there and stored without the number. A restart is required.

### Backup permissions

`ha_manage_backup` is mandatory and remains enabled when listed in
`DISABLED_TOOLS`. Use the **Backups** tab in the web Settings UI to control
its actions:

- **Allow full HA snapshot actions** is on by default. Turning it off blocks
  every `scope="snapshot"` action, including listing; `scope="edits"` remains
  available. Deletion is only available through `ha_manage_backup`, also
  requires **Allow snapshot deletion**, and remains subject to its snapshot
  protections. The same switch decides whether AI assistants can change how
  many automatic backups and app update backups are kept, or for how long,
  because Home Assistant deletes the ones that are no longer kept.
- **Make backup management read-only** is off by default. Turning it on allows
  edit-backup list, view, and diff, plus snapshot list while snapshot actions
  are enabled. It blocks manual create, restore (including edit restores),
  delete, and changes to Home Assistant's backup settings. Automatic pre-edit
  backups continue.

These settings restrict AI calls to `ha_manage_backup` and the equivalent
backup services and commands sent through `ha_call_service`
(`hassio.backup_*`, `hassio.restore_*`, `backup.create*`, `backup/` snapshot
and backup settings commands, and Supervisor `/backups` and `/mounts/options`
requests). Full snapshot deletion through
`ha_call_service` is refused; use `ha_manage_backup`. Code Mode is a beta
escape hatch and is not fully covered by these settings. Scripts and
automations that call these services run inside Home Assistant and are not
covered. Human backup actions in the settings page remain available. App
saves require a restart; other installations apply saved overrides
immediately. An explicitly set environment variable locks its setting in the
UI. Disabling snapshot actions takes precedence over read-only listing.

### Template helper backups

Template helper edit backups capture persisted options through the HA-MCP custom component, using either its Server entry or File & YAML Tools entry. Helper edits, generic integration options edits, and deletion capture the stable config-entry identity and entity ID/name mapping. Capture refuses degraded secret scrubbing. Restoring an existing helper requires a fresh safety backup, removes optional settings absent from the snapshot, and verifies persisted options.

For Template backup listing and bulk deletion, filter by the config-entry ID returned as `entity_id` by capture. Capture accepts an entity alias; the history filters use the stable config-entry ID. Recreation reports its replacement config-entry ID and saved entity mapping separately.

If the original entry has been deleted, restore recreates the helper and reports its new config-entry ID. The saved entity ID and custom name are restored when available; an occupied entity ID is refused before creation. Older snapshots without entity metadata cannot preserve renamed entity IDs. If a collision or verification failure occurs after creation, the new helper and source backup are retained and the result reports the new entry for inspection. Other entity/device registry settings are not restored. Helper and integration edits through the same server wait until restore finishes; other Home Assistant clients are outside this coordination. Failed or uncertain restores report their outcome and safe refusal reasons; inspect the current helper before retrying.

### Zigbee, Z-Wave and Matter network data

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
See [parameter reads, freshness, and examples](zwave-parameter-reads.md).

`ha_manage_radio(radio="lorawan", command="lorawan/devices/list")` lists the
LoRaWAN devices the connected network servers report, with their latest radio
data, also those Home Assistant has no device for.

### Devices on the network, serial ports and the web server

From Home Assistant 2027.1 and with `ha_mcp_tools`, `ha_get_system_health` also
reads what Home Assistant's own tools say about these. Ask for a section in
`include`: `dhcp_devices`, `ssdp_devices` and `zeroconf_services` (what Home
Assistant has seen on the local network, set up or not), `serial_ports`,
`network_adapters`, `http_config`, `ip_bans` and `webhooks` (without their
secret IDs).

### Entity visibility filter (opt-in)

By default the agent sees every entity. If auto-generated diagnostic or helper
entities clutter search and overview results, you can hide a chosen set of them
from the *collection* read tools (`ha_search`, `ha_get_overview`). In its default
form this is **noise reduction, not access control** – a hidden entity is still
returned by a direct `ha_get_state` / `ha_get_entity` on its `entity_id`, and
still appears in automation, dashboard, and template content, so do not rely on
the default filter as a security boundary. The opt-in **[Enforce mode](#enforce-mode)**
below turns it into a genuine read barrier: with `"enforce": true`, direct reads
of a hidden entity are concealed and content reads that would surface one are
refused across tool reads, except for the deliberately unrestricted-by-default
`ha_report_issue` diagnostic path described below.

**Default form: reads only – it does not gate control tools.** Without enforce
mode the filter only scopes what the *collection read* tools return. It does
**not** stop an agent from calling a service on a hidden `entity_id`: gating
writes is a separate concern handled by the Tool Security Policies engine (which
matches on a call's arguments), not by visibility. In the default form,
visibility is deliberately read-scoping only, precisely because it is noise
reduction and cannot be a security boundary (content-bearing reads such as
automation and template bodies would leak hidden entities anyway). Enforce mode
changes this by also concealing hidden entities named in a write call's arguments
(see below).

The easiest way to configure it is the **Entity Visibility** tab in the ha-mcp
settings UI (enable toggle, category checkboxes, area/label fields, per-entity
denylist). It reads and writes the same file described below, so either surface
works.

The filter is off until `entity_visibility.json` exists in the ha-mcp data
directory (the same directory as `tool_policy.json`; `/data` in the app) with
`"enabled": true`:

```json
{
  "version": 1,
  "enabled": true,
  "exclude_categories": ["diagnostic", "config"],
  "exclude_hidden": false,
  "deny_entity_ids": [],
  "exclude_areas": [],
  "exclude_labels": [],
  "allow_entity_ids": [],
  "allow_areas": [],
  "allow_labels": [],
  "respect_assist_exposure": false,
  "enforce": false,
  "restrict_report_issue": false
}
```

The filter uses a precedence ladder:

- **Hard excludes.** `deny_entity_ids` and concrete `exclude_areas` /
  `exclude_labels` entries always hide a matching entity, even if an allowlist
  also matches it. These settings represent an explicit conflict resolution:
  deny/exclude wins.
- **Broad filters.** `exclude_categories` hides Home Assistant's `diagnostic` and
  `config` categories; unknown values are ignored and surfaced as a `warnings`
  entry on the next read. Set `exclude_hidden: true` to also hide entities marked
  hidden in Home Assistant. These broad filters apply normally when no allowlist
  is active.
- **Allowlist.** The moment any of `allow_entity_ids` / `allow_areas` /
  `allow_labels` is non-empty, the filter enters *restrict* mode: nonmatching
  entities are hidden, including entities added later. A matching entity is
  authorized past the broad category, Home Assistant hidden-state, and Assist
  exposure filters. Hard `deny_entity_ids`, `exclude_areas`, and `exclude_labels`
  conflicts still win. Leave all three allowlist fields empty to disable restrict
  mode.
- **Respect Assist exposure.** With `respect_assist_exposure: true` the filter
  hides entities not effectively exposed to Home Assistant's Assist
  (`conversation`) assistant, mirroring `async_should_expose` (an explicit
  per-entity exposure override wins; otherwise, if the instance exposes new
  entities, the entity's domain and device-class defaults decide). This broad
  filter is not fetched or applied while an effective allowlist remains active.
  If an area/label allowlist degrades open because the entity registry is empty
  and no `allow_entity_ids` are configured, no allow match remains to authorize
  past Assist, so this filter applies again.
  With the `ha_mcp_tools` component installed, an entity's exposure is read
  inside Home Assistant from the settings it stores, an explicit un-expose
  included. Without the component, the decision is reconstructed client-side from
  two extra websocket reads per search: the set of entities explicitly exposed to
  the assistant (`expose_entity/list`, which reports only the *exposed* ones) and
  the "expose new entities" flag that drives the default branch; if either read
  fails the dimension is skipped with a `warnings` note rather than hiding
  everything. A registry entity's explicit override (exposed *or* un-exposed) is read directly from the entity-registry
  `options` the registry list already carries, so an explicit un-expose is honored.
  One limit without the component: for an entity that lives only in the state
  machine (a YAML/template entity with no entity-registry entry), HA surfaces it
  through `expose_entity/list` only when it is *exposed*; an explicit un-expose cannot be
  observed there, so such an entity falls to its domain/device-class default and
  stays visible (fail-open).

#### Enforce mode

Set `"enforce": true` (or the **Enforce mode** toggle in the Entity Visibility
tab) to turn the same hidden set into a genuine read barrier applied across tool
reads, not just `ha_search` / `ha_get_overview`. The default exception is
`ha_report_issue`, described below. `enforce` is not a hide dimension: it does
not change *which* entities are hidden, only how strongly the hiding is applied.
So it has no effect unless the filter is also `enabled` with at least one active hide
dimension. What it covers:

- **Direct reads are concealed.** A call whose arguments name a hidden entity_id
  exactly (`ha_get_state`, `ha_get_history`, …) is refused *before the tool
  runs* with a canonical `ENTITY_NOT_FOUND`, so the entity's state and
  attributes never flow. Concealment of *existence* is best-effort: per-tool
  not-found shapes vary (a bulk `ha_get_state` normally partial-succeeds, and
  details/suggestions differ per tool), so a caller deliberately comparing
  error shapes may infer that an id is hidden rather than absent. A bulk read
  that lists one hidden entity among others is also refused as a whole. Retry
  without the hidden id to read the rest.
- **Collection reads omit** hidden entities, exactly as they do without enforce.
  In enforce mode this extends to `ha_search`'s configuration-body matches: an
  automation, script, scene, helper, or dashboard record that references a
  hidden entity is omitted from the config results. (In the default soft mode
  such records still appear; that is the documented soft-filter behavior.)
- **Allowed state reads filter hidden content.** A JSON `ha_get_state` result for
  a visible entity may contain fields, mapping keys, list items, or related
  records that name hidden entities (for example, a person's diagnostic device
  trackers). That content is omitted while the visible entity's own state is
  returned. Because attribute values derive from related entities (the person's
  coordinates come from its trackers), the whole `attributes` mapping is omitted
  when any of its content names a hidden entity. The response receives a
  warning listing the omitted JSON paths and pointing to the Entity Visibility
  settings, so an agent can tell a filtered field from a missing one. Non-JSON
  output, a shape that cannot carry the warning, or any hidden reference left
  after filtering is refused by the normal outbound scan.
- **Other content reads are refused on contact.** An ordinary dashboard config,
  template result, automation/script body, trace, log, or file read whose output
  would surface a hidden entity_id is refused with a generic
  `ENTITY_VISIBILITY_ENFORCED` error that never names the matched id. The id
  counts wherever it stands in the output, also run together with other
  characters (`12sensor.foo`). A longer word is exempt when it is another
  entity's own id (`binary_sensor.foo`), or text from the call's own arguments
  that the result or an error repeats. A leftover reference in a dashboard or
  an automation, such as `sensor.foo_old` to an entity that no longer exists,
  is therefore refused while `sensor.foo` is hidden. A hidden entity's friendly
  name counts too, as a phrase of its own, so a list of names and states is
  refused like a list of ids. A name does not count where it is, or is part
  of, a visible entity's, a device's or an area's name or a config entry's
  title (a lock named after its device would otherwise close every listing of
  that device, so that lock's name and state are returned), nor where the
  output repeats an argument of the call that held it. A name of a single word
  is not scanned for: it cannot be told from ordinary text. Nor is the name
  "Home Assistant", which Core gives its built-in conversation agent
  (`conversation.home_assistant`).
- **Writes naming a hidden entity are concealed too.** The inbound argument scan
  applies to *every* tool, including service calls: a `ha_call_service` targeting
  a hidden entity_id is concealed as not-found, so an agent cannot confirm the
  entity by trying to control it. A `target` that reaches a hidden entity without
  naming it (an area, floor, device or label, `all`, or a template) leaves it out
  and acts on the rest. A visible group still acts on all its members.
  `ha_call_assist` runs Home Assistant's Assist tools as if a hidden entity did
  not exist: an area, a floor or a whole domain leaves it out, and its friendly
  name gets Home Assistant's own "No entities matched the name". A visible group
  that is named still acts on all its members here too, hidden ones included.
- **Bare script, scene and automation keys are concealed as well.** The
  script, scene and automation config tools also accept a bare storage key
  (`unlock_house`) or config `id` (`1727266720448`) instead of the entity_id,
  and Home Assistant exposes every script as a `script.<storage key>` service.
  When such a key belongs to a hidden script, scene or automation (including
  a renamed one whose key no longer matches its entity_id), the
  `ha_config_get_*` / `ha_config_set_*` / `ha_config_remove_*` call, a
  `ha_get_automation_traces` call for `script.<storage key>` or with `domain`
  and `item_id` naming a hidden script or automation, or a `ha_call_service`
  with `domain: script` and that key as `service`, is concealed as not-found
  too. A script or automation body that calls `script.<storage key>`, a raw
  `trace/*` command or result naming the key, and an `ha_read_file` /
  `ha_config_get_yaml` read, an `ha_write_file` or `ha_config_set_yaml` write or
  an `ha_delete_file` delete of a file that defines a hidden item are refused,
  the write and delete before their auto-backup is taken. The configuration
  check that answers a YAML write or restore leaves a hidden script or
  automation out of the items it reports. An automation without an `id` is the
  exception: it has no config `id` to match, so it is not left out of those
  items, and the file that defines it is not refused. When the outbound name
  scan then catches its alias in a write's answer, the call is answered
  `ENTITY_VISIBILITY_ENFORCED` although the write was applied. A YAML write's
  `reload_log` and `repair_issues` leave out every entry that the domain of a
  hidden script, scene or automation logged or raised (an
  integration's platform of that domain included), because Home Assistant
  names such an item by its alias, and every other entry that names a hidden
  item's key, config `id` or entity_id or a friendly name the outbound name
  scan matches. A file defines a
  hidden item when Home Assistant's loader takes part of the item's definition
  from it: `scripts.yaml`, `scenes.yaml` and `automations.yaml`, a package, or
  any file pulled in with `!include` or `!include_dir_*`. The whole file counts,
  even when only a `tail_lines` or `yaml_path` slice is asked for. A copy Home
  Assistant does not load passes this check, including a file an agent makes
  into such a copy by rewriting the file that includes it: the check reads the
  files on disk, not the configuration Home Assistant has loaded. A file that
  holds a single value, or no text at all (only numbers, booleans or nulls), can
  pass it too: `!include` names the included value after the including file,
  and `!include_dir_merge_list` keeps only each file's items. What such a read
  returns is still scanned like any other output. Core's log files
  and `secrets.yaml` are not checked. `ha_manage_backup(scope="edits")` likewise
  refuses to show, compare, restore or take a backup of a file that defines a
  hidden item, and a legacy backup that could not be read or whose name does not
  map to exactly one file. Any backup whose file no longer defines the item
  stays readable.
  If the configuration does not load, or the component cannot be reached or
  lacks the check, these calls are refused, except that a broken configuration
  stays repairable: while it does not load, a whole-file `ha_write_file`, a
  confirmed `ha_delete_file` and a backup `restore` still run, so the backup
  such a write, delete or restore takes is not checked and can hold a hidden
  definition.
  An agent can cause that state itself, with a YAML error in an included
  file it may write. Such a backup is taken even of a file the file tools
  may read but not change, and it turns readable once the configuration
  loads again and the file no longer defines the item. A hidden definition
  in a file these calls can replace (by default one under `www/`, `themes/`,
  `custom_templates/` or `dashboards/`, plus any path added in the File &
  YAML Tools permissions, or one a backup `restore` puts back) is therefore
  not concealed from an agent set on reading it, and one in any other file
  once that file no longer defines it.
  Elsewhere,
  because keys and ids now count, enforce mode can also refuse a read that
  only shares a hidden entity's key or id.
  An automation's bare `identifier` is only ever read as its config `id`.

What it deliberately **refuses** (their output cannot be text-scanned): sandbox
code execution via `ha_manage_custom_tool` (`code` / `run_saved`; pure
`list_saved` stays allowed) and screenshot/pixel output
(`ha_get_dashboard_screenshot`, `ha_config_get_dashboard` with
`include_screenshot`, or `ha_config_set_dashboard` with `return_screenshot`).

`ha_get_camera_image` checks whether the requested camera or image entity is
visible. Home Assistant serves its pixels without scanning them for hidden
entity data. A camera might show a sensitive display, and an image entity can
render another entity's data directly, for example in a chart or map. Hide the
camera or image entity too (by denylist or area) when its output is sensitive.

`ha_get_skill_guide` and `ha_search_tools` are always **exempt**: they return
bundled docs and tool schemas, never Home Assistant data, and their examples can
name an entity_id you have hidden. The best-practices text on a write tool's
result or error (the bundled guide and the checker's warnings) is exempt too,
because its fixed examples can name such an entity_id. One of the checker's
warnings, on the order of keys in a `variables` block, also repeats key names
from the config it checks: when the tool builds that config from what is stored
(`python_transform`, `take_control_of_blueprint`), a key can name a hidden
entity_id, and that warning returns it unscanned. The developer-mode tool
`ha_dev_manage_mcp_server` is exempt too: developer mode is a development and
testing override that can change settings and restart the server, and it may
bypass entity visibility, so a stored security-policy rule naming a hidden entity_id is
returned as written.

Another surface is deliberately **exempt by default**: `ha_report_issue`.
While `"restrict_report_issue": false`, it bypasses both visibility scans on
every call (not only during a registry failure) and can return diagnostic
fields such as core, app/add-on, recent, and startup logs that contain hidden
entity_ids. This keeps the troubleshooting path available when visibility
configuration or Home Assistant registry inputs are the problem. Set
`"restrict_report_issue": true` to scan and refuse it like other tool reads.

Except for those always-exempt tools and that default diagnostic escape hatch,
enforce mode **fails closed**:
if the entity registry (or the config file itself) cannot be loaded, the server
falls back to the last good read from this session. With none available, tool
calls are refused rather than risk leaking a restricted entity. A failing or
outdated `ha_mcp_tools` component gets no such fallback: that state can last, so
tool calls are refused with the component's own error. If no
config can be read, `ha_report_issue` follows its safe unrestricted default;
if a last-good config opted it in, it fails closed too.

For ordinary tool calls the resolved hidden set is cached for ~30s, so an
area/label membership change in Home Assistant can take up to that long to take
effect for the area/label dimensions (a config edit in the settings UI applies
on the next call). Trace queries are the exception: `ha_get_automation_traces`
and a `trace/*` `ws_command` through `ha_call_service` re-read the entity
registry on every call, so an automation or script registered since the last
read still has its trace key concealed. That forced read has no last-good
fallback: when it fails, the trace call is refused.

Because refuse-on-contact applies to the *whole* hidden set, broad hide
dimensions make refusals frequent: with the default `diagnostic`/`config`
category excludes still active, any log, automation, or dashboard read that
mentions a diagnostic entity is refused wholesale. Enforce mode works best with
a *targeted* deny (the private areas, labels, or entity_ids you need concealed)
rather than broad decluttering dimensions.

**Honest residual limits.** This is a strong barrier against *incidental*
exposure, not a cryptographic guarantee. A Jinja template (or code) that *derives*
a hidden entity's state without ever naming its entity_id or its friendly name (e.g.
`{{ states | selectattr('state','eq','on') | list | count }}`, or a list of bare
states) cannot be caught by a text scan. Treat enforce mode as robust protection against an agent stumbling
onto hidden entities, not as a boundary against an adversarial prompt author who
is deliberately trying to exfiltrate a hidden entity's state.

`version` drives optimistic-concurrency for the settings UI (it bumps
on each save so two tabs can't clobber each other); when hand-editing the file,
leave it as-is. The config is read live per request, so edits apply on the next
call. A missing file leaves the filter off; an *invalid* one leaves the filter
off for search/overview (with a `warnings` note) while enforce-mode safety falls
back to the session's last good config; with none, tool calls are refused until
the file is fixed (see *Enforce mode* above). When the filter is enabled but the
registry read degrades, registry-derived dimensions (categories, hidden-state,
areas, labels, Assist) are skipped with a `warnings` note; `deny_entity_ids` and
`allow_entity_ids`, which need no registry data, still apply.

### A rule gates one tool, not one capability

Policies apply to individual tools. Other tools may perform the same action,
and a rule does not follow the capability across them: requiring approval for
`ha_call_event` does not restrict event firing through `ha_call_service`,
whose raw `ws_command` escape hatch reaches the same WebSocket command, and a
rule on `ha_call_service` does not hold a device switched with `ha_call_assist`.

That is deliberate: gating one tool must not silently withdraw another. Write
the rules for every tool that reaches what you want held. One partial
safety net exists: an unmatched `ws_command` call is held whenever the policy
has any rule targeting `ha_call_service` or `*`, so the escape hatch cannot
slip past a policy that already watches that tool.

`ha_call_assist` takes an entity ID, but also a friendly name, an area, a floor
or no target, which reach entities the call does not name. Under a require-approval
list a rule on one entity (`args.data.name`) also holds those calls, and under
an allow list it never approves them. The same goes for a rule on
`args.data.domain` when the call gives no domain. A call that names an entity ID
has the domain of that ID. A field sent blank counts as not given, as Home
Assistant takes it. A rule on `args.data.area` or `args.data.floor` therefore
judges only an area or floor the call gives: `area` equals `Hall` does not hold a
call that reaches the hall with a blank area, or with none.

With `llm_api`, `ha_call_assist` runs any tool Home Assistant or an integration
gives assistants, not only device control. A rule on one entity holds every such
call and approves none. An allow rule on `ha_call_assist` approves these calls
only when it has a condition on `args.llm_api`, or gives the whole of `args` to
equal. `ha_manage_pipeline` made them before, and a require-approval rule on it
still holds them, with `args.command` as the tool's name. A disabled
`ha_manage_pipeline` no longer turns them off: hold them with a rule on
`ha_call_assist` that has a condition on `args.llm_api`, or disable that tool.

### Getting notified when a tool call is waiting for approval

A held call waits up to `wait_seconds` for your decision. **You approve or
deny in the settings UI or through your configured Home Assistant approval
automation;** nothing the AI client sends can approve a call.

How the wait looks depends on the client:

- **Clients using MCP 2026-07-28 that support elicitation:** if the call is
  still waiting after about ten seconds, the client shows you a short form
  saying the call is waiting in the Tool Security Policies tab, and the
  approval window you set. Accepting the form does not approve the call: it
  continues once you have both approved it in that tab and accepted the
  form, in either order, within the window. Decline the form to cancel the
  call. Dismissing it stops waiting: the client gets the approval-required
  error and can call again once you approve.
- **All other clients:** the call waits the whole window. If you decide in
  time it completes; otherwise the client gets an approval-required error
  telling it to wait for your approval and call again.

Nested calls inside custom scripts always use the blocking wait, because
resuming a script could repeat earlier actions. A service call whose target
Home Assistant works out while it runs (an area, floor, device or label, or
`all`) or with a template in any argument, and a scene write with
`capture_devices`, can only use their own approval within the original wait
window; a fresh call requires a fresh approval.

A rule in **Tool Security Policies** holds the call and shows it in the
settings UI, which only helps while that tab is open. Every held request is
also announced on the Home Assistant event bus as
`ha_mcp_approval_requested`, so you can build your own notification around
it. To use one of the examples on this page, create a new automation (or
script), open the ⋮ menu, choose **Edit in YAML**, paste it and save:

```yaml
alias: Notify me about pending ha-mcp approvals
triggers:
  - trigger: event
    event_type: ha_mcp_approval_requested
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: "Approval needed: {{ trigger.event.data.tool_name }}"
      message: "{{ trigger.event.data.args }}"
      data:
        # Opens the panel on the tab and card this request names.
        # clickAction is Android, url is iOS; the app ignores the other.
        clickAction: "/ha-mcp?tab=tool-security-policies&token={{ trigger.event.data.token }}"
        url: "/ha-mcp?tab=tool-security-policies&token={{ trigger.event.data.token }}"
```

A dashboard shortcut has no token to name, so it can ask for the pending list
itself. `/ha-mcp?tab=tool-security-policies&focus=pending` opens the tab and
scrolls to the list once it has rendered:

```yaml
type: button
name: Approvals
icon: mdi:shield-check
tap_action:
  action: navigate
  navigation_path: /ha-mcp?tab=tool-security-policies&focus=pending
```

A link that does carry a `token` still scrolls to that request's card; `focus`
only applies when no token is given.

The event data carries `token`, `tool_name`, `args`, `created_at` and
`expires_at`, plus `matched_rule` whenever a rule matched the call: the rule's
`tool_name` and `when`, and a `reason` when the rule reads an argument its tool
no longer takes, so it holds every call of that tool. A policy
can also gate a call no rule matched, through one of the fail-safes for raw
WebSocket commands and for scene writes with `capture_entities` or
`capture_devices`. Then there is no rule to name and the key is absent.

Two things to know about `args`: each value is capped, so a long one is
shortened with an `omitted` marker and the settings UI stays the place to
read it in full; and the event bus reaches every listener, so treat those
arguments as you would any other bus traffic. The cap is a size limit, not
a redaction: a short argument is broadcast exactly as it is.

The announcement is one best-effort attempt per held request, not a
delivery guarantee. If firing the event fails or times out it is logged as
a warning and the request still waits in the settings UI; nothing re-sends
it. A retry of the same call joins the same held request and is not
announced a second time (one request, one notification), except for the
single-use requests below, where each fresh call gets its own. Only a request
that is replaced by a new one is announced again, with the new token; the
token from the previous event is dead by then.

A `ha_call_service` request whose target Home Assistant works out while it
runs or that holds a template, a `ha_call_assist` request that runs an Assist
tool (no `llm_api`) without naming an entity ID, and a `ha_config_set_scene`
request with `capture_devices`, is announced with `single_use: true` and
**no** `expires_at`. It is bound to the one call that created it
and is gone once that call stops waiting, which is well before the policy's
TTL. Approving it later does nothing, and the agent has to call the tool
again.

Every other request stays approvable for the policy's `approval_ttl_minutes`
even after the blocked call gave up waiting after `wait_seconds`: approve it
in the tab and the agent's next identical call goes through, which is what
the error tells the agent to do.

If no event arrives at all, check the token the server authenticates with:
Home Assistant only accepts `POST /api/events/<type>` from an admin user, so
a standalone install running on a non-admin long-lived token does not fire
the event and logs that to the server log and nowhere else. The embedded
component requires an administrator's token, so it is not affected.

Approving happens in the Tool Security Policies tab by default. Answering
from an automation is possible too, behind a switch and a PIN; see the next
question. (`ha_dev_manage_mcp_server` can also decide a pending request, but only
where two separate settings are both on: developer mode, and
`dev_tools_security_policy_access`. That is a testing tool and it says so.)

### Approving several requests at once

When more than one request is waiting, the Pending list shows **Approve all**
and **Deny all** below the cards. One click decides the requests on the page
at that moment, and **Approve all** first asks you to confirm how many
requests, and for which tools. A request that arrives after the click stays
pending.

Nothing about a single request changes: each is decided exactly as if you
had pressed the button on its own card, for its own tool, arguments and
expiry. If a request expired or was decided elsewhere in the meantime, the
others are still decided, and the page says how many were and names the tools
whose requests were not.

Requests collect in the list because a request outlives the call that made
it. A call that is not decided within `wait_seconds` ends with the
approval-required error, and its request stays in the list for
`approval_ttl_minutes` (the single-use requests above excepted). So let the
agent make its calls one after another, approve them together, and have it
repeat them. A shorter `wait_seconds` makes that quicker.

Every request is still announced by its own `ha_mcp_approval_requested` event.
To get one notification for the list instead of one per request, give the
notification a fixed `tag`, so each new request replaces it, and link to the
list:

```yaml
alias: Notify me once about pending ha-mcp approvals
mode: queued
triggers:
  - trigger: event
    event_type: ha_mcp_approval_requested
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: ha-mcp approvals waiting
      message: "Latest: {{ trigger.event.data.tool_name }}"
      data:
        tag: ha_mcp_pending
        clickAction: /ha-mcp?tab=tool-security-policies&focus=pending
        url: /ha-mcp?tab=tool-security-policies&focus=pending
```

An `ha_mcp_approval_response` event still decides one request, the one whose
token it carries.

### Approving or denying from a notification instead of the settings tab

Off by default. On the **Tool Security Policies** tab, set an approval PIN
and switch on *Allow approve/deny from Home Assistant events*. A pending
request is then decided by firing `ha_mcp_approval_response` with the token
from the request event, a decision and the PIN. This script does that:

```yaml
alias: Answer ha-mcp request
mode: parallel
fields:
  token:
    description: The token from the ha_mcp_approval_requested event
  decision:
    description: approve or deny
sequence:
  - condition: template
    value_template: "{{ context.user_id == 'YOUR_USER_ID' }}"
  - event: ha_mcp_approval_response
    event_data:
      token: "{{ token }}"
      decision: "{{ decision }}"
      pin: "YOUR_PIN"  # the PIN set on the Tool Security Policies tab
```

Run it from a dashboard button or Developer Tools, passing the token the
request event carried. The server does not care how the event was fired,
which is exactly the limitation below.

Whatever fires the response holds the PIN, so it has to check who asked.
Without the condition, an agent could run the script itself and approve its
own request without ever knowing the PIN. `YOUR_USER_ID` is the ID of your
own Home Assistant user (Settings > People > Users, with advanced mode on).
The check only tells you and the agent apart when the server signs in as
another user than yours. The app (add-on) does. The embedded integration does
when it runs on the account its setup asks you to create for it, but not on a
token of your own pasted instead; give a standalone server a token of its own
user too. It gives no protection when the server, or a client, signs in to
Home Assistant as you.

To answer from the phone without opening Home Assistant, give the
notification Approve and Deny buttons. The first automation shows the
request: its tool, its arguments and when it expires.

```yaml
alias: Ask me about pending ha-mcp approvals
mode: parallel
triggers:
  - trigger: event
    event_type: ha_mcp_approval_requested
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: "Approval needed: {{ trigger.event.data.tool_name }}"
      message: >-
        {{ trigger.event.data.args }}
        {% if trigger.event.data.expires_at %}(expires {{ trigger.event.data.expires_at }}){% endif %}
      data:
        tag: "ha_mcp_{{ trigger.event.data.token }}"
        actions:
          - action: "HA_MCP_APPROVE_{{ trigger.event.data.token }}"
            title: Approve
          - action: "HA_MCP_DENY_{{ trigger.event.data.token }}"
            title: Deny
```

The second answers it when you press a button. The Companion app reports the
press as the user it is signed in as, so the trigger's `context` takes only
your own presses, and the token in the button's action means a button
answers only the request it came with:

```yaml
alias: Answer ha-mcp approvals from the notification
mode: parallel
triggers:
  - trigger: event
    event_type: mobile_app_notification_action
    context:
      user_id: YOUR_USER_ID
conditions:
  - "{{ trigger.event.data.action.startswith('HA_MCP_') }}"
actions:
  - event: ha_mcp_approval_response
    event_data:
      # HA_MCP_<DECISION>_<token>; the token itself may contain "_".
      token: "{{ trigger.event.data.action.split('_', 3)[3] }}"
      decision: "{{ trigger.event.data.action.split('_', 3)[2] | lower }}"
      pin: "YOUR_PIN"  # the PIN set on the Tool Security Policies tab
```

The arguments in the message are capped like the event's (see above), so a
long one is cut short; to see it whole, open the request in the settings UI.

The PIN in these is plain text, so an agent with enough access can read it.
It can only use it by firing `ha_mcp_approval_response`, and these are the
tools that can make that happen: `ha_call_event`, `ha_call_service`, `ha_config_set_automation` and
`ha_config_set_script` (an automation or script it writes can fire the event),
plus `ha_write_file` if you added `automations.yaml` or `scripts.yaml` as a
custom write path. The safest setup gates every one of them unconditionally:
switch on *security gated* for each on the **Tools** tab, so every call to
them asks you first. In an allow list, leave them out of every rule instead.

**What the PIN does and does not protect.** Home Assistant cannot tell an
event fired by your automation from one fired by an AI agent: the agent can
author an automation of its own, and an automation-fired event carries
neither a distinguishing origin nor a user. The PIN is therefore the only
thing separating them, and an agent with enough access can obtain it: by
asking you, or by writing an automation that reads it out of a response
event you fire. Switching this on accepts that. Leaving it off means no
event can decide a request, so an agent has no way to approve its own
requests over the bus. (It says nothing about the developer tool above,
which stays available wherever developer mode and
`dev_tools_security_policy_access` are both on.) The PIN is stored as a
salted hash and is set only through the settings UI: no MCP tool takes it,
returns it, or can write the file it lives in. Five wrong PINs within five
minutes close the channel for the rest of that window; the Pending list in the
settings UI, which the server itself serves, keeps working throughout. (The
stdio sidecar's settings page sets the PIN and edits the policy, but cannot
list or decide pending approvals: those live in the server process it cannot
reach.) The PIN is kept out of the policy document on purpose, so no surface
that reads or writes policy (the settings UI, `ha_manage_security_policy`, a
version-conflict error body) carries it. The file itself is mode 0600 and
holds only the digest; on an embedded install it lives under the `.ha_mcp`
folder of your configuration directory, where the component's non-overridable
deny floor blocks its filename on read, write and deletion, and keeps it out
of directory listings. Adding that folder to the component's **Extra file
paths** setting therefore cannot hand a tool the digest. But it does grant
read *and* write over everything else in there, which is its own decision to
make.

Removing the PIN switches the feature off with it. Events that arrive
without a matching PIN are refused and logged at WARNING. An event that
arrives while the feature is off is refused too, but logged at INFO. While
the switch has been off for every request announced so far, nothing has
subscribed to the response event at all, so such an event is never even
received. Either way, the request stays pending and decidable in the tab.

### Finding out what became of a response

Every response event the server can make sense of is answered on the bus with
`ha_mcp_approval_result`, best effort, on the same terms as the announcement.
A result that cannot be delivered is logged rather than raised, and the
decision itself stands either way:

```yaml
automation:
  - alias: Tell me whether my approval landed
    triggers:
      - trigger: event
        event_type: ha_mcp_approval_result
    actions:
      - action: notify.mobile_app_my_phone
        data:
          message: >-
            {{ trigger.event.data.decision }} →
            {{ 'applied' if trigger.event.data.applied else
               trigger.event.data.reason }}
```

The payload carries `token`, the `decision` that was asked for, whether it was
`applied`, and a `reason`. `tool_name` appears only once the response has been
accepted and the token looked up. A refused response never names a tool, not
even for a token that exists: whoever fired it has not authenticated, and
answering would tell them which tokens are live and what they gate. Past that
point the field is still absent for an expired or invented token, because
there is then nothing to name. The reason is one of `applied`, `expired`,
`unknown_token`, `already_decided`, `wrong_pin`, `no_pin`, `pin_not_set`,
`pin_unusable`, `rate_limited`, `feature_off` or `policy_unreadable`: short
tokens, so an automation can branch on them without matching prose.

Four things it deliberately does not do.

It never carries the PIN or its digest, in any form, not even a hint about
how close a wrong one was.

It makes no claim about **who** responded. The bus cannot tell a response
your automation fired from one an agent wrote itself, so nothing in the
payload pretends it can. That limitation is the same one the PIN exists to
bound, and it does not change here.

`applied: true` means the decision that was asked for was applied: an approval
let the held call run, a denial rejected it. It is **not** a report that the
tool then succeeded. The tool reports that in its own result.

And silence is **not** a refusal. A result is produced only for a well-formed
response the server actually received. Fire a response before anything has
subscribed (the case while the feature has never been switched on), and there
is no result event, because nothing was listening. An event whose
data is not an object, or whose `token` or `decision` is missing or invalid, is
dropped with a log line and no result: there is nothing in it to answer. A
well-formed response that does arrive is answered where it can be, including
when the feature was switched off after the subscription opened: that one comes
back with the reason `feature_off`. Where the credentials the result would be
fired with cannot be resolved at all, the decision still stands and the result
event does not go out. An automation that treats a missing result as a denial
will be wrong in exactly the case where you most need to open the settings
tab. Use the reason when one arrives, and the tab when none does.

**If you run more than one ha-mcp server against the same Home Assistant**, and
more than one of them has this channel open, every response event reaches all
of them. Only the server that announced the request holds the token, so it is
the one that decides. The others answer the same event on their own terms:
`unknown_token` for a token they never issued, or a refusal if the PIN was
wrong, which they check before they look the token up. Note two consequences
before you wire an automation to this: one response can produce several
result events, only one of which is the deciding server's, and each server
counts the wrong PIN against its own budget, so a run of bad guesses closes the
channel on all of them at once rather than on one at a time. Matching on the
tool name picks out the deciding server's result, since only it can name the
tool; a refusal names none, by design. Several clients sharing one server do
not run into any of this. It takes two servers on one Home Assistant.

---

## Feedback & Help

We'd love to hear how you're using ha-mcp!

- **[GitHub Discussions](https://github.com/homeassistant-ai/ha-mcp/discussions)**: Share how you use it, ask questions, show off your automations
- **[GitHub Issues](https://github.com/homeassistant-ai/ha-mcp/issues)**: Report bugs or request features
- **[Home Assistant Forum](https://community.home-assistant.io/t/brand-new-claude-ai-chatgpt-integration-ha-mcp/937847)**: Community discussion thread
