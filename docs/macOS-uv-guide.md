# macOS Setup Guide

Control Home Assistant with Claude Desktop in about 10 minutes.

**Works with free Claude account** - no subscription needed.

## Step 1: Create a Claude Account

Go to [claude.ai](https://claude.ai) and create a free account.

## Step 2: Connect to the demo Home Assistant

Open the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/), choose **uvx (Python)** or **Docker**, and select Claude Desktop. Use `https://ha-mcp-demo-server.qc-h.net` for the Home Assistant URL and `demo` for the token. Start the HTTP server and copy the generated client configuration into Claude Desktop.

## Step 3: Install or Restart Claude Desktop

Download and install **Claude Desktop** from [claude.ai/download](https://claude.ai/download).

Already have it? Restart it: **Claude menu → Quit Claude**, then reopen.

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

## Troubleshooting

### Can't connect to local Home Assistant?

If the demo server works but your local HA (`192.168.x.x`) doesn't:

1. **macOS Local Network Privacy (Sequoia 15+)** — macOS may silently block the terminal running HA-MCP from accessing local network IPs. Check **System Settings → Privacy & Security → Local Network**. As a workaround, use an SSH tunnel:
   ```bash
   ssh -N -L 8123:localhost:8123 user@your-ha-server-ip
   ```
   Then set `HOMEASSISTANT_URL` to `http://localhost:8123`.

2. **Firewall software** — Little Snitch, Lulu, or similar tools may block `python`/`node` connections from your HA-MCP process. Add firewall rules to allow them.

3. **http:// vs https://** — HA in container mode (Docker, K3s) uses HTTP by default. Use `http://` unless you configured SSL/TLS.

4. **Python 3.14 required** — ha-mcp requires Python 3.14+. Older versions get outdated ha-mcp with known bugs. Install Python with `brew install python@3.14`. To restart the server, repeat the complete uvx startup steps from the [Setup Wizard](https://homeassistant-ai.github.io/ha-mcp/setup/) with your existing Home Assistant credentials and any custom host, port and secret path. In a new terminal, set those environment variables again before starting the server.

See the [FAQ](FAQ.md) for full details.

---

Having issues? See the **[FAQ & Troubleshooting Guide](FAQ.md)**.
