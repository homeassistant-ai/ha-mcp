# Windows Setup Guide

Control Home Assistant with Claude Desktop in about 10 minutes.

**Works with free Claude account** - no subscription needed.

## Step 1: Create a Claude Account

Go to [claude.ai](https://claude.ai) and create a free account.

## Step 2: Connect to the demo Home Assistant

Open the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/), choose **uvx (Python)** or **Docker**, and select Claude Desktop. Use `https://ha-mcp-demo-server.qc-h.net` for the Home Assistant URL and `demo` for the token. Start the HTTP server and copy the generated client configuration into Claude Desktop.

Claude Desktop reads `%APPDATA%\Claude\claude_desktop_config.json`. If you installed it from the **Microsoft Store**, run this in PowerShell to find your config path (current Store builds use `%LOCALAPPDATA%\Claude-Data`, older ones the package's `LocalCache`):

```powershell
$pkg = Get-AppxPackage -Name Claude -ErrorAction SilentlyContinue | Select-Object -First 1
$dirs = @("$env:APPDATA\Claude")
if ($pkg) { $dirs = @("$env:LOCALAPPDATA\Claude-Data\$($pkg.PackageFamilyName)", "$env:LOCALAPPDATA\Packages\$($pkg.PackageFamilyName)\LocalCache\Roaming\Claude") }
$dir = @($dirs | Where-Object { Test-Path $_ })[0]; if (-not $dir) { $dir = $dirs[0] }
"$dir\claude_desktop_config.json"
```

## Step 3: Install or Restart Claude Desktop

Download and install **Claude Desktop** from [claude.ai/download](https://claude.ai/download).

Already have it? Restart it: **File → Exit**, then reopen.

## Step 4: Test It

Open Claude Desktop and ask:

```
Can you see my Home Assistant?
```

Claude should respond with a list of entities from the demo environment (lights, sensors, switches, etc.).

## Step 5: Explore the Demo

The demo environment is a real Home Assistant you can experiment with:

- **Web UI:** https://ha-mcp-demo-server.qc-h.net
- **Login:** `mcp` / `mcp`
- **Note:** Resets weekly - your changes won't persist

Try asking Claude:
- "Turn on the kitchen lights"
- "What's the temperature in the living room?"
- "Create an automation that turns off all lights at midnight"

## Step 6: Connect Your Home Assistant

For uvx, stop the demo process. For `docker run`, run `docker stop ha-mcp` and `docker rm ha-mcp` to free the container name. Keep the settings volume. For Compose, update the credentials and run `docker compose up -d`. Follow the Setup Wizard instructions with your own Home Assistant URL and a long-lived access token from your Home Assistant profile.

## Step 7: Share Your Feedback

We'd love to hear how you're using ha-mcp!

- **[GitHub Discussions](https://github.com/homeassistant-ai/ha-mcp/discussions)** — Share your automations, ask questions
- **[GitHub Issues](https://github.com/homeassistant-ai/ha-mcp/issues)** — Report bugs or request features

---

Having issues? See the **[FAQ & Troubleshooting Guide](FAQ.md)**.
