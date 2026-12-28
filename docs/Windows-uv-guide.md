# Windows Setup Guide

Control Home Assistant with Claude Desktop in about 10 minutes.

**Works with a free Claude account.** No subscription needed.

## Step 1: Create a Claude Account

Go to [claude.ai](https://claude.ai) and create a free account.

## Step 2: Connect to your Home Assistant

Open the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/), choose **uvx (Python)** or **Docker**, and select Claude Desktop. Use your Home Assistant URL and a long-lived access token from your Home Assistant profile. Start the HTTP server and copy the generated client configuration into Claude Desktop.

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
List my Home Assistant entities without making any changes.
```

Claude should list entities from your Home Assistant instance.

## Step 5: Share Your Feedback

Tell us how you use ha-mcp:

- **[GitHub Discussions](https://github.com/homeassistant-ai/ha-mcp/discussions)**: share your automations and ask questions
- **[GitHub Issues](https://github.com/homeassistant-ai/ha-mcp/issues)**: report bugs or request features

---

Having issues? See the **[FAQ & Troubleshooting Guide](FAQ.md)**.
