#!/usr/bin/env bash
# One-time setup of the public relay: a small Ubuntu 22.04/24.04 VPS with a public IP.
#
#   sudo bash setup-relay.sh --pubkey "ssh-ed25519 AAAA... claude-remote-tunnel" [--domain my.example.com] [--port 18787]
#
# What it does (idempotent):
#   1. Caddy (HTTPS via Let's Encrypt) -> 127.0.0.1:<port>. No domain? <ip-with-dashes>.sslip.io.
#   2. A locked-down user "cdr-tunnel" for the PC's tunnel key: it may only open the one reverse
#      port on loopback. No shell, no -L forwarding, no password.
#   3. Firewall: only 22, 80, 443 inbound (ufw). fail2ban for sshd. Automatic security updates.
#   4. sshd: no passwords, no root login -- only if the invoking admin already has a key login.
set -euo pipefail
PORT=18787; DOMAIN=""; PUBKEY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift 2;;
    --domain) DOMAIN="$2"; shift 2;;
    --pubkey) PUBKEY="$2"; shift 2;;
    *) echo "unknown option $1"; exit 2;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
[ -n "$PUBKEY" ] || { echo "--pubkey is required (the PC's tunnel public key)"; exit 2; }
case "$PUBKEY" in ssh-ed25519\ *|ssh-rsa\ *|ecdsa-sha2-*) ;; *) echo "--pubkey does not look like an ssh public key"; exit 2;; esac

if [ -z "$DOMAIN" ]; then
  IP=$(curl -fsS4 --max-time 10 https://api.ipify.org || true)
  [ -n "$IP" ] || { echo "cannot detect the public IP; pass --domain"; exit 1; }
  DOMAIN="${IP//./-}.sslip.io"
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q caddy ufw fail2ban unattended-upgrades >/dev/null

# 1. Caddy
cat > /etc/caddy/Caddyfile <<EOF
$DOMAIN {
	header Strict-Transport-Security "max-age=31536000"
	reverse_proxy 127.0.0.1:$PORT {
		flush_interval -1
	}
}
EOF
systemctl enable --now caddy >/dev/null
systemctl reload caddy

# 2. tunnel-only user
id cdr-tunnel >/dev/null 2>&1 || useradd --create-home --shell /usr/sbin/nologin cdr-tunnel
install -d -m 700 -o cdr-tunnel -g cdr-tunnel /home/cdr-tunnel/.ssh
echo "restrict,port-forwarding,permitlisten=\"127.0.0.1:$PORT\",permitopen=\"127.0.0.1:9\",command=\"/usr/sbin/nologin\" $PUBKEY" \
  > /home/cdr-tunnel/.ssh/authorized_keys
chown cdr-tunnel:cdr-tunnel /home/cdr-tunnel/.ssh/authorized_keys
chmod 600 /home/cdr-tunnel/.ssh/authorized_keys

# 3. firewall, fail2ban, updates
ufw allow 22/tcp >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null; ufw allow 443/udp >/dev/null
ufw --force enable >/dev/null
systemctl enable --now fail2ban >/dev/null
dpkg-reconfigure -f noninteractive unattended-upgrades >/dev/null || true

# 4. sshd hardening, only when it cannot lock the admin out
ADMIN="${SUDO_USER:-}"
if [ -n "$ADMIN" ] && [ "$ADMIN" != root ] && [ -s "$(getent passwd "$ADMIN" | cut -d: -f6)/.ssh/authorized_keys" ]; then
  cat > /etc/ssh/sshd_config.d/10-claude-remote.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
GatewayPorts no
EOF
  sshd -t && systemctl reload ssh 2>/dev/null || systemctl reload sshd
  echo "sshd: passwords and root login disabled"
else
  echo "sshd left unchanged (run this with sudo from an admin account that logs in with a key to harden it)"
fi

echo
echo "Relay ready: https://$DOMAIN  (shows 502 until the PC's tunnel is up)"
echo "On the PC, add to ~/.ssh/config:"
echo "  Host claude-relay"
echo "      HostName $DOMAIN"
echo "      User cdr-tunnel"
echo "      IdentityFile ~/.ssh/claude_remote_tunnel"
echo "      IdentitiesOnly yes"
echo "then: scripts\\install.ps1 -RelayHost claude-relay -RelayPort $PORT"
