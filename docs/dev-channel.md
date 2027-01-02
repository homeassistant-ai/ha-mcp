# Dev Channel

The dev channel gives early access to features, bug fixes, and improvements as soon as they are merged to master, before the twice-monthly stable release.

**Who should use this:**
- Contributors testing their PRs
- Issue reporters verifying fixes
- Early adopters who want the latest features

**Important:** Dev releases (`.devN`) may contain bugs. For production, use stable releases.

**Home Assistant version:** while a Home Assistant beta is out, the dev channel can need that beta. The Marketplace and the app store then name the version they need instead of installing.

## Release Schedule

| Channel | When Updated | Package/Tag |
|---------|--------------|-------------|
| **Dev** | Every push to master | `ha-mcp-dev` / `:dev` |
| **Stable** | 1st and 15th of each month (from 10:00 UTC), and after each monthly Home Assistant release | `ha-mcp` / `:latest` |

**Docker tags at a glance** (image `ghcr.io/homeassistant-ai/ha-mcp`):

- `:latest` / `:stable`: the most recent stable release. Both point at the same image. Docker pulls `:latest` when no tag is given. Use `:stable` to make "stable only" explicit in a compose file or config.
- `:dev`: the rolling dev channel, rebuilt on every push to master.
- `:dev-<sha>`: an immutable tag pinned to one dev build (see the Docker section below).

`:latest` tracks only stable, never dev.

## Installation Methods

The commands below start the HTTP server on every network interface at
`/mcp`. For a client on the same machine, bind it to that machine: set
`MCP_HOST=127.0.0.1` for uvx, pip and uv, or publish the port as
`-p 127.0.0.1:8086:8086` for Docker. For clients on other machines, set a
high-entropy `MCP_SECRET_PATH`; the
[Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) generates one.

### uvx (Recommended)

The simplest method. It needs no installation and no virtual environment:

```bash
# Run the dev version as an HTTP server
uvx --python 3.14 --from ha-mcp-dev ha-mcp-web
```

**Check version:**
```bash
uvx --python 3.14 ha-mcp-dev --version
# Output: ha-mcp 6.3.1.dev140
```

**Switch back to stable:**
```bash
uvx --python 3.14 --from ha-mcp@latest ha-mcp-web
```

**Config changes required:** None. Uses the same `HOMEASSISTANT_URL` and `HOMEASSISTANT_TOKEN` environment variables.

### pip (Alternative)

To install the package instead:

```bash
# Install system-wide (requires sudo/admin on some systems)
pip install --user ha-mcp-dev

# Run the installed HTTP server
ha-mcp-web
```

**Check version:**
```bash
pip show ha-mcp-dev | grep Version
```

**Switch back to stable:**
```bash
pip uninstall ha-mcp-dev -y
pip install --user ha-mcp
```

### uv (Alternative)

With uv's package installer:

```bash
# Create a virtual environment (one-time setup)
uv venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install dev version
uv pip install ha-mcp-dev

# Run the HTTP server
ha-mcp-web
```

**Check version:**
```bash
uv pip show ha-mcp-dev | grep Version
```

**Switch back to stable:**
```bash
uv pip uninstall ha-mcp-dev
uv pip install ha-mcp
```

### Docker

Dev images are published to GitHub Container Registry with the `dev` tag.

**Pull the dev image:**
```bash
docker pull ghcr.io/homeassistant-ai/ha-mcp:dev
```

**Pin a specific dev build:**

Every dev build is also published under an immutable `:dev-<sha>` tag (the short commit SHA), so you can pin one exact build. This helps when you verify a fix on a specific commit. Unlike `:dev`, a `:dev-<sha>` tag never moves:
```bash
docker pull ghcr.io/homeassistant-ai/ha-mcp:dev-a1b2c3d
```

These commands mount `ha-mcp-dev-data` rather than the `ha-mcp-data` volume the
stable recipes use, so trying a dev build never writes to the settings your
stable install depends on. A dev build can save data that a released version
does not expect to read back.

**Run the HTTP server:**
```bash
docker run -d -p 8086:8086 \
  -v ha-mcp-dev-data:/home/mcpuser/.ha-mcp \
  -e HOMEASSISTANT_URL=http://your-ha-instance:8123 \
  -e HOMEASSISTANT_TOKEN=your_token \
  ghcr.io/homeassistant-ai/ha-mcp:dev ha-mcp-web
```

**Config changes required:** Change the image tag from `latest` to `dev`:
```diff
- ghcr.io/homeassistant-ai/ha-mcp:latest
+ ghcr.io/homeassistant-ai/ha-mcp:dev
```

**Switch back to stable:**
```bash
docker pull ghcr.io/homeassistant-ai/ha-mcp:latest
# Stop your dev container and start a new one with :latest tag
```

### Home Assistant app (add-on)

The dev channel is available as a **separate app (add-on)** in the Home Assistant App store.

**To use the dev channel:**

1. Open Home Assistant
2. Go to **Settings** → **Apps** → **Install app**
3. Search for **"Home Assistant MCP Server (Dev)"**
4. Click **Install**
5. Configure with your token (if not using auto-discovery)
6. Start the app

**Key differences from the stable app:**

| Property | Stable | Dev |
|----------|--------|-----|
| **Name** | Home Assistant MCP Server | Home Assistant MCP Server (Dev) |
| **Slug** | `ha_mcp` | `ha_mcp_dev` |
| **Stage** | Stable | Experimental |
| **Updates** | 1st and 15th of each month, and after each monthly Home Assistant release | Every master push |

**Can I run both?** Yes. You can install both apps at the same time. They use different slugs and configuration.

**Switch back to stable:** Stop the dev app, then start or install the stable "Home Assistant MCP Server" app.

### Claude Desktop Configuration

If you use Claude Desktop, update your `claude_desktop_config.json`:

**Location:**
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Windows (traditional installer):** `%APPDATA%\Claude\claude_desktop_config.json`
- **Windows (Microsoft Store):** path varies by package. See the [Windows setup guide](https://homeassistant-ai.github.io/ha-mcp/guide-windows) for a detection snippet

Claude Desktop connects to the HTTP server above through `mcp-remote`. The [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) generates that entry. Switching between dev and stable changes only the server command, not this config.

## Checking Your Version

The easiest way to check your version:

```bash
# With uvx
uvx --python 3.14 ha-mcp-dev --version

# With pip
pip show ha-mcp-dev | grep Version

# With uv
uv pip show ha-mcp-dev | grep Version

# With Docker
docker run --rm ghcr.io/homeassistant-ai/ha-mcp:dev ha-mcp --version
```

Dev versions use the format `6.3.1.dev140`, where `.dev140` means the 140th commit since the last stable release.

## Reporting Issues

If you find a problem in a dev release:

1. **Note the exact version number** (e.g., `6.3.1.dev140`)
2. **Check if the issue exists in stable**: try the [latest stable release](https://github.com/homeassistant-ai/ha-mcp/releases/latest) to confirm it is dev-specific
3. **Report the issue:**
   - If it's a regression (worked in stable, broken in dev), comment on the related PR or issue
   - If it's a new bug, [open a bug report](https://github.com/homeassistant-ai/ha-mcp/issues/new?template=runtime_bug.yml) and include:
     - The dev version number
     - Whether it reproduces in stable
     - Steps to reproduce

## See Also

- [Main Documentation](../README.md)
- [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/)
- [FAQ & Troubleshooting](https://homeassistant-ai.github.io/ha-mcp/faq/)
- [Contributing Guide](../CONTRIBUTING.md)
