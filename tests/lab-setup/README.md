# ha-mcp Lab Setup

This directory contains scripts for setting up a persistent Home Assistant test environment, useful for demos, development, and integration testing.

## Requirements

- Ubuntu/Debian Linux server (tested on Debian 12)
- Minimum specs: **2 vCPU, 4GB RAM, 20GB disk** (Home Assistant uses ~1.5GB RAM; 6GB swap is created automatically for headroom)
- A non-root user with `sudo` access
- Domain name pointing to the server's IP (for HTTPS; optional for local-only)
- Ports **80** and **443** open inbound (for Caddy + Let's Encrypt)

## Quick Start

```bash
# 1. SSH in as a non-root user (e.g. the default GCP/AWS/Azure user)
# 2. Download and run:
curl -fsSL https://raw.githubusercontent.com/homeassistant-ai/ha-mcp/master/tests/lab-setup/setup-ha-mcp.sh -o setup-ha-mcp.sh
chmod +x setup-ha-mcp.sh
sudo ./setup-ha-mcp.sh your-domain.example.com
```

> **Important:** Use `sudo ./setup-ha-mcp.sh`, not `sudo su -` followed by `./setup-ha-mcp.sh`.
> The script uses `$SUDO_USER` to identify which user to configure. Running as root directly loses that information and the script will exit with an error.
>
> If calling from a **root cron job**, set it explicitly:
> `SUDO_USER=youruser ./setup-ha-mcp.sh your-domain.example.com`

Setup takes about 3–10 minutes on subsequent runs. Allow up to 15 minutes on first install when the ~600 MB HA image must be pulled. Home Assistant starts automatically.

## What It Does

The setup script is **idempotent** (safe to re-run) and performs:

1. **Swap** — Creates 6GB swap for small VMs
2. **Packages** — Installs curl, git, ca-certificates, gnupg
3. **Docker** — Via official get.docker.com script
4. **uv** — Python package manager for running ha-mcp
5. **ha-mcp repo** — Clones to `~/ha-mcp`, pulls an existing checkout, or safely replaces an incomplete checkout left by an interrupted deployment
6. **Systemd service** — Removes legacy user/root cron deployments, then creates `hamcp-demo.service` (starts on boot, exits+restarts if HA container dies) and two timers: `hamcp-demo-reset.timer` (daily at 19:00 UTC: fresh HA restart, 2h before nightly CI check) and `hamcp-demo-update.timer` (daily at 03:00 UTC: restart only when the published stable release changes)
7. **Caddy** — Reverse proxy with automatic Let's Encrypt TLS for your domain
8. **Unattended upgrades** — Auto-updates OS packages, reboots at 4am if needed
9. **Container cleanup** — Removes stale HA containers and any leaked processes
10. **Start** — Launches `hamcp-demo` via systemd and waits for Home Assistant to become ready

## Access

After setup:

| | URL |
|---|---|
| Local | http://localhost:8123 |
| External | https://your-domain.example.com |
| Credentials | `dev` / `dev` |

## Managing the Service

```bash
# Status
sudo systemctl status hamcp-demo

# Restart (e.g. after manual code changes)
sudo systemctl restart hamcp-demo

# Live logs
sudo journalctl -u hamcp-demo -f

# Daily update timer (03:00 UTC) — next run and last result
sudo systemctl list-timers hamcp-demo-update.timer
sudo journalctl -u hamcp-demo-update --no-pager -n 20

# Daily reset timer (19:00 UTC) — next run and last result
sudo systemctl list-timers hamcp-demo-reset.timer
sudo journalctl -u hamcp-demo-reset --no-pager -n 10
```

## Logs

```bash
# Service log (startup, HA output, errors)
sudo journalctl -u hamcp-demo -f

# Home Assistant container logs
docker logs -f $(docker ps --filter "ancestor=ghcr.io/home-assistant/home-assistant" -q)
```

## Troubleshooting

### Home Assistant not starting
```bash
sudo journalctl -u hamcp-demo --no-pager -n 50
docker ps -a
```

### Caddy certificate issues
```bash
sudo journalctl -u caddy --no-pager -n 30
# Force renewal by restarting Caddy
sudo systemctl restart caddy
```

### Restart the environment
```bash
sudo systemctl restart hamcp-demo
```

### Full reset

Run `sudo systemctl start hamcp-demo-reset.service`. This removes any
orphaned `hamcp-public-demo` container and rebuilds its configuration from
the selected release. Only temporary HA configs under the dedicated
`/var/cache/hamcp-demo` directory are cleaned. Legacy installations with
unnamed containers need a one-time check of the port owner before migration.

## Embedded public demo and release deployment

`setup-ha-mcp.sh` installs Caddy and the systemd units on the demo VM.
Each start recreates a demo Home Assistant container from the selected
release's test configuration, adds the integration shipped with that
release, and seeds its embedded server. The public MCP connection is
`https://ha-mcp-demo-server.qc-h.net/api/webhook/mcp_public_demo`.
The container enforces `READ_ONLY_MODE=true` and publishes Home Assistant
only on the host loopback, behind Caddy.

`deploy-demo-release.sh` selects the latest published stable release and
atomically updates the `~/ha-mcp-demo/current` symlink. Preview tags are
outside this automatic path. The host checkout supplies the launcher.
When HACS requires a ZIP, the selector installs the published Marketplace
bundle. Before switching, the selector checks PyPI up to ten times, 20
seconds apart, for the exact ha-mcp version pinned in the new manifest.
If publication is delayed, the current demo keeps running and the next
timer run retries. Bundled releases without a pin skip this check.
Startup waits for an MCP handshake. A failed upgrade switches
back to the previous release for the next service start. Successful starts
retain the active and previous release and clean up older recorded images.
Check `journalctl -u hamcp-demo -u hamcp-demo-update` after failures.
The daily check in `demo-health.yml` probes both HTTPS and MCP.
 To roll back, point `current` at the previous
release on disk and restart `hamcp-demo`. The fallback update timer can
reselect the latest stable release, so pause it while investigating.

## GitHub deployment access

On the demo host, run `sudo bash setup-demo-deploy-ssh.sh PUBLIC_KEY_FILE`
with a dedicated Ed25519 public key. The listener on TCP 2222 accepts only
the deployment account. Its forced command can only start the release
update unit. Keep regular administrative SSH access separate.

Allow TCP 2222 to the demo VM through its cloud firewall. Record the host
key printed by the setup script in the repository variable
`DEMO_SSH_KNOWN_HOSTS`. Store the corresponding private key as
`DEMO_SSH_KEY` in the GitHub Actions `demo-production` environment and
restrict deployments to the `master` branch. The workflow attempts the
deployment after the stable release workflow succeeds. It connects with
strict host key checking and verifies the MCP handshake from outside.
