# macOS Setup Guide

Control Home Assistant with Claude Desktop in about 10 minutes.

**Works with a free Claude account.** No subscription needed.

## Step 1: Create a Claude Account

Go to [claude.ai](https://claude.ai) and create a free account.

## Step 2: Connect to your Home Assistant

Open the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/), choose **uvx (Python)** or **Docker**, and select Claude Desktop. Use your Home Assistant URL and a long-lived access token from your Home Assistant profile. Start the HTTP server and copy the generated client configuration into Claude Desktop.

## Step 3: Install or Restart Claude Desktop

Download and install **Claude Desktop** from [claude.ai/download](https://claude.ai/download).

Already have it? Restart it: **Claude menu → Quit Claude**, then reopen.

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

## Troubleshooting

### Can't connect to local Home Assistant?

If you cannot connect to local HA (`192.168.x.x`):

1. **macOS Local Network Privacy (Sequoia 15+)**: macOS may silently block the terminal running HA-MCP from reaching local network IPs. Check **System Settings → Privacy & Security → Local Network**. As a workaround, use an SSH tunnel:
   ```bash
   ssh -N -L 8123:localhost:8123 user@your-ha-server-ip
   ```
   Then set `HOMEASSISTANT_URL` to `http://localhost:8123`.

2. **Firewall software**: Little Snitch, Lulu, or similar tools may block `python`/`node` connections from your HA-MCP process. Add firewall rules to allow them.

3. **http:// vs https://**: HA in container mode (Docker, K3s) uses HTTP by default. Use `http://` unless you configured SSL/TLS.

4. **Python 3.14 required**: ha-mcp requires Python 3.14+. Older Python versions get an outdated ha-mcp with known bugs. Install Python with `brew install python@3.14`. To restart the server, repeat all the uvx startup steps from the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) with your existing Home Assistant credentials and any custom host, port and secret path. In a new terminal, set those environment variables again before starting the server.

See the [FAQ](FAQ.md) for full details.

---

Having issues? See the **[FAQ & Troubleshooting Guide](FAQ.md)**.
