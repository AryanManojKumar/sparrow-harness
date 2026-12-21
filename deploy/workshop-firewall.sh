#!/usr/bin/env bash
# The workshop server's outbound rules for the user the workshop runs as.
#
# The agent's jail shares the network on purpose: it browses, fetches images,
# and its plugins call out. What it must never reach is
#   - the cloud's instance metadata service (169.254.169.254), which describes
#     the machine and, given an identity, hands out cloud credentials;
#   - the private network, i.e. the office server — except the gateway port,
#     which is how its model calls are made.
# The internet stays open. Rules apply ONLY to $WORKSHOP_USER: the OS, cloud
# agents and root are untouched, so nothing else on the machine breaks.
#
# Idempotent: rebuilds its own chains each time. Run as root, e.g. from the
# workshop's systemd unit (ExecStartPre=+…) so the rules exist before it starts.
#
#   GATEWAY_IP=10.0.0.2 deploy/workshop-firewall.sh            apply
#   GATEWAY_IP=10.0.0.2 deploy/workshop-firewall.sh --check    show the chains
#
# The workshop then verifies them from inside a jail at startup
# (WORKSHOP_REQUIRE_ISOLATION=1, backend/src/sparrow/workshop/isolation.py).
set -euo pipefail

WORKSHOP_USER="${WORKSHOP_USER:-sparrow}"
GATEWAY_IP="${GATEWAY_IP:?set GATEWAY_IP to the office server private address}"
GATEWAY_PORT="${GATEWAY_PORT:-8001}"
METADATA=169.254.169.254
CHAIN=SPARROW-WORKSHOP

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
id "$WORKSHOP_USER" >/dev/null 2>&1 || { echo "no user $WORKSHOP_USER" >&2; exit 1; }
UID_="$(id -u "$WORKSHOP_USER")"

if [ "${1:-}" = "--check" ]; then
  iptables -S "$CHAIN"; ip6tables -S "$CHAIN"; exit 0
fi

apply() {   # $1 = iptables | ip6tables
  local t="$1"
  $t -N "$CHAIN" 2>/dev/null || $t -F "$CHAIN"
  # Jump from OUTPUT for this user only, exactly once.
  $t -C OUTPUT -m owner --uid-owner "$UID_" -j "$CHAIN" 2>/dev/null \
    || $t -I OUTPUT 1 -m owner --uid-owner "$UID_" -j "$CHAIN"
  $t -A "$CHAIN" -o lo -j RETURN                                      # its own local servers
  $t -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
}

apply iptables
# DNS: on Oracle (and most clouds) the resolver shares the metadata address.
# Allow 53 there, refuse everything else on it — the metadata API is port 80.
iptables -A "$CHAIN" -d "$METADATA" -p udp --dport 53 -j RETURN
iptables -A "$CHAIN" -d "$METADATA" -p tcp --dport 53 -j RETURN
iptables -A "$CHAIN" -d "$GATEWAY_IP" -p tcp --dport "$GATEWAY_PORT" -j RETURN
for net in 169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10; do
  iptables -A "$CHAIN" -d "$net" -j REJECT --reject-with icmp-admin-prohibited
done
iptables -A "$CHAIN" -j RETURN                                        # the internet

apply ip6tables
for net in fe80::/10 fc00::/7; do                                     # link-local, private
  ip6tables -A "$CHAIN" -d "$net" -j REJECT
done
ip6tables -A "$CHAIN" -j RETURN

# Survive a reboot where the distro supports it (Ubuntu: iptables-persistent).
if command -v netfilter-persistent >/dev/null 2>&1; then
  netfilter-persistent save >/dev/null
fi
echo "workshop firewall applied for $WORKSHOP_USER (uid $UID_): metadata and private"
echo "network refused, gateway $GATEWAY_IP:$GATEWAY_PORT and the internet allowed"
