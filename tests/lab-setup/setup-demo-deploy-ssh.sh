#!/usr/bin/env bash
# Install a separate, key-only listener for the release deploy action.
set -euo pipefail

key=${1:?usage: sudo bash setup-demo-deploy-ssh.sh OPENSSH_PUBLIC_KEY_FILE}
[[ $(id -u) == 0 ]] || exit 1
[[ $(wc -l < "$key") == 1 ]] || exit 1
read -r key_type key_data _ < "$key"
[[ "$key_type" == ssh-ed25519 && "$key_data" =~ ^[A-Za-z0-9+/]+={0,2}$ ]] || exit 1
ssh-keygen -lf "$key" >/dev/null

id demo-deploy >/dev/null 2>&1 || useradd --system --no-create-home --shell /bin/sh demo-deploy
install -d -m 0755 /run/sshd
printf 'restrict ssh-ed25519 %s\n' "$key_data" > /etc/ssh/hamcp-demo-authorized-key
chmod 0644 /etc/ssh/hamcp-demo-authorized-key
cat > /etc/ssh/sshd_config.hamcp-demo <<'EOF'
Port 2222
HostKey /etc/ssh/ssh_host_ed25519_key
PidFile /run/sshd-hamcp-demo.pid
UsePAM yes
AllowUsers demo-deploy
PermitRootLogin no
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthorizedKeysFile /etc/ssh/hamcp-demo-authorized-key
DisableForwarding yes
PermitTTY no
PermitUserRC no
ForceCommand /usr/bin/sudo -n /usr/bin/systemctl start hamcp-demo-update.service
EOF
/usr/sbin/sshd -t -f /etc/ssh/sshd_config.hamcp-demo

rule=$(mktemp)
trap 'rm -f "$rule"' EXIT
printf '%s\n' 'demo-deploy ALL=(root) NOPASSWD: /usr/bin/systemctl start hamcp-demo-update.service' > "$rule"
visudo -cf "$rule"
install -m 0440 "$rule" /etc/sudoers.d/hamcp-demo-deploy
cat > /etc/systemd/system/hamcp-demo-ssh.service <<'EOF'
[Unit]
Description=Restricted HA-MCP demo deployment SSH listener
After=network.target

[Service]
ExecStart=/usr/sbin/sshd -D -f /etc/ssh/sshd_config.hamcp-demo
RuntimeDirectory=sshd
RuntimeDirectoryPreserve=yes
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable hamcp-demo-ssh.service
systemctl restart hamcp-demo-ssh.service

read -r host_type host_key _ < /etc/ssh/ssh_host_ed25519_key.pub
printf '[ha-mcp-demo-server.qc-h.net]:2222 %s %s\n' "$host_type" "$host_key"
