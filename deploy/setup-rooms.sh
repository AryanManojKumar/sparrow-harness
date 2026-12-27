#!/usr/bin/env bash
# The office on a fresh Ubuntu 24.04 machine, when each project has a container of
# its own (RUNNING.md 6.7, 6.10): website, API, gateway, and the one door through
# which rooms reach the gateway. No workshop and no browser here.
#
#   sudo git clone <repo> /srv/sparrow
#   sudo /srv/sparrow/deploy/setup-rooms.sh
#
# deploy/azure/setup.sh has left the settings it knows in /etc/sparrow/azure.env.
# The first run lists what else to fill in; run it again after that, and to update.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=deploy/lib.sh
. "$REPO/deploy/lib.sh"

require_server
install_packages caddy
create_user
install_libraries ""

say "Settings"
make_settings
GIVEN=/etc/sparrow/azure.env
if [ -f "$GIVEN" ]; then
  while IFS='=' read -r name value; do
    case "$name" in
      SPARROW_ROOMS|SPARROW_ROOM_*|SPARROW_OFFICE_PUBLIC_IP|DATABASE_URL)
        set_value "$ENV_FILE" "$name" "$value" ;;
      *) die "$GIVEN has a line this script does not know" ;;
    esac
  done < "$GIVEN"
  rm -f "$GIVEN"
  echo "took what deploy/azure/setup.sh sent"
fi
mkdir -p /etc/sparrow
# Loopback: rooms come through Caddy, and nothing else has business with it.
printf 'OFFICE_PRIVATE_IP=127.0.0.1\nSPARROW_GATEWAY_URL=http://127.0.0.1:8001\n' > /etc/sparrow/office.env

say "The door for rooms"
DOOR="$(sed -n 's#^SPARROW_ROOM_LLM_URL=https://\([a-z0-9.-]*\)/llm/v1$#\1#p' "$ENV_FILE")"
[ -n "$DOOR" ] || die "backend/.env has no SPARROW_ROOM_LLM_URL like https://<name>/llm/v1 (deploy/azure/setup.sh)"
sed "s/^ROOMS_DOOR/$DOOR/" "$HOME_DIR/deploy/caddy/Caddyfile" > /etc/caddy/Caddyfile
chmod 644 /etc/caddy/Caddyfile
caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile >/dev/null 2>&1 \
  || die "Caddy refuses its settings: caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile"

build_website

say "Log rotation, service files"
as_app "mkdir -p logs projects rooms"
install -m 644 "$HOME_DIR/deploy/logrotate/sparrow" /etc/logrotate.d/sparrow
install_units sparrow-gateway.service sparrow-office.service sparrow-console.service \
  sparrow-watchdog.service sparrow-watchdog.timer sparrow-sleeper.service sparrow-sleeper.timer

start_when_ready office "" sparrow-gateway.service sparrow-office.service \
  sparrow-console.service sparrow-watchdog.timer sparrow-sleeper.timer caddy.service

say "Office ready"
echo "The website answers on http://127.0.0.1:3000 only. Point the Cloudflare Tunnel there."
