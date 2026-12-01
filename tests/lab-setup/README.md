# Public Home Assistant demo

`setup-ha-mcp.sh` installs Caddy and the systemd units on the demo VM.
Each start recreates a demo Home Assistant container from the selected
release's test configuration, adds the integration shipped with that
release, and seeds its embedded server. The public MCP connection is
`https://ha-mcp-demo-server.qc-h.net/api/webhook/mcp_public_demo`.
The container enforces `READ_ONLY_MODE=true` and publishes Home Assistant
only on the host loopback, behind Caddy.

`deploy-demo-release.sh` selects the latest published stable release and
atomically updates the `~/ha-mcp-demo/current` symlink. Preview tags are
outside this automatic path. To roll back, point `current` at the previous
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
