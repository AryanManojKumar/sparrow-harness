#!/usr/bin/env bash
# The office AND the workshop on ONE Ubuntu 24.04 machine. Two servers are safer
# (RUNNING.md §6.5); this is for a small alpha on a small budget.
#
#   sudo git clone <repo> /srv/sparrow
#   sudo /srv/sparrow/deploy/setup-one.sh
#
# What keeps the halves apart without a second machine:
#   - the workshop runs as another Linux user, who cannot look inside the office's
#     folder (no keys, no sign-in secrets, no projects) and cannot change the code
#     it runs: that belongs to a third user, who runs nothing;
#   - a firewall for that user: of this machine it may reach the gateway only;
#   - a ceiling on the memory of all sites together.
# The ElevenLabs key belongs in the vault (cloudflare/vault), not here.
#
# Run it again after filling in what it asks for, and to update.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "$REPO/deploy/lib.sh"
require_server

IP="${PRIVATE_IP:-$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')}"
is_ip "$IP" || die "could not find this machine's private address; give PRIVATE_IP=10.0.0.4"
# SSH, console, office, workshop, and where cloudflared answers about itself.
OFFICE_PORTS="22 3000 8000 8100 20241 20242 20243 20244 20245"
SHOP=/srv/sparrow-workshop
RUNS=sparrow-workshop           # runs the workshop
OWNS=sparrow-code               # owns its code; runs nothing but the installers
as_owner() { sudo -u "$OWNS" -H env UV_PYTHON_INSTALL_DIR="$SHOP/python" \
  PLAYWRIGHT_BROWSERS_PATH="$SHOP/browsers" bash -c "umask 027; cd '$SHOP' && $1"; }

say "The office"
OFFICE_READY=1
OFFICE_PRIVATE_IP="$IP" WORKSHOP_PRIVATE_IP="$IP" bash "$REPO/deploy/setup-office.sh" || OFFICE_READY=
[ -f "$REPO/backend/.env" ] || die "the office was not set up (see above)"

say "The workshop's users and folder"
apt-get install -y -q rsync
id "$OWNS" >/dev/null 2>&1 || useradd -m -s /bin/bash "$OWNS"
id "$RUNS" >/dev/null 2>&1 || useradd -m -s /bin/bash "$RUNS"
chmod 750 "/home/$OWNS" "/home/$RUNS"
install -d -o "$OWNS" -g "$RUNS" -m 2750 "$SHOP"
install -d -o "$RUNS" -g "$RUNS" -m 750 "$SHOP/workshop-data" "$SHOP/logs"
# The same version as the office, without its settings: git knows nothing of them.
NEW="$(sudo -u "$OWNS" mktemp -d)"
sudo -u "$APP_USER" git -C "$REPO" archive HEAD backend scaffold | sudo -u "$OWNS" tar -x -C "$NEW"
for part in backend scaffold; do
  sudo -u "$OWNS" rsync -a --delete --chmod=D2750,Fg+r,Fg-w,o-rwx --exclude .venv --exclude node_modules \
    --exclude workshop.env "$NEW/$part" "$SHOP/"
done
sudo -u "$OWNS" rm -rf "$NEW"

[ -x "/home/$OWNS/.local/bin/uv" ] || as_owner 'curl -LsSf https://astral.sh/uv/install.sh | sh'
as_owner "cd backend && ~/.local/bin/uv sync --frozen --extra workshop && .venv/bin/playwright install chromium"
as_owner "cd scaffold && npx -y $PNPM install --frozen-lockfile"
# The installers copy files with their own group. The workshop must read them all
# (and still change none).
chgrp -R -h "$RUNS" "$SHOP/backend" "$SHOP/scaffold" "$SHOP/browsers"
[ ! -d "$SHOP/python" ] || chgrp -R -h "$RUNS" "$SHOP/python"
chmod -R g-w,o-rwx "$SHOP/backend" "$SHOP/scaffold" "$SHOP/browsers"
if has_systemd; then loginctl enable-linger "$RUNS"; fi

# Whatever the rules above say, look: git and the installers have modes of their own.
LOOSE="$(cd / && sudo -u "$RUNS" find "$SHOP" -path "$SHOP/workshop-data" -prune -o -path "$SHOP/logs" -prune -o \
  ! -type l -writable -print -quit)" || die "could not check the workshop's folder"
[ -z "$LOOSE" ] || die "the workshop could change its own code: $LOOSE"

say "The workshop's settings"
TOKEN="$(sed -n 's/^WORKSHOP_TOKEN=//p' "$REPO/backend/.env")"
[ -n "$TOKEN" ] || die "backend/.env has no WORKSHOP_TOKEN"
FORBIDDEN=""
for port in $OFFICE_PORTS; do
  FORBIDDEN="$FORBIDDEN${FORBIDDEN:+,}127.0.0.1:$port,$IP:$port"
done
# Root's file, which the workshop may read and not change.
install -o root -g "$RUNS" -m 640 /dev/null "$SHOP/backend/workshop.env"
cat > "$SHOP/backend/workshop.env" <<SETTINGS
WORKSHOP_TOKEN=$TOKEN
WORKSHOP_ROOT=$SHOP/workshop-data
WORKSHOP_LLM_URL=http://$IP:8001/llm/v1
WORKSHOP_FORBIDDEN=$FORBIDDEN
WORKSHOP_NEIGHBOUR=$HOME_DIR
SETTINGS
printf 'GATEWAY_IP=%s\nWORKSHOP_USER=%s\nOFFICE_PORTS="%s"\nWORKSHOP_LISTEN=127.0.0.1\n' \
  "$IP" "$RUNS" "$OFFICE_PORTS" > /etc/sparrow/firewall.env
set_value "$REPO/backend/.env" WORKSHOP_URL "http://127.0.0.1:8100"
grep -q '^SPARROW_MAX_BUILDS=.' "$REPO/backend/.env" || set_value "$REPO/backend/.env" SPARROW_MAX_BUILDS 1

say "Firewall, memory ceiling, service"
install_firewall
allow_only "$IP" 8100
cp "$REPO/deploy/systemd/sparrow-workshop-one.service" /etc/systemd/system/sparrow-workshop.service
if ! sudo -u "$RUNS" -H env PLAYWRIGHT_BROWSERS_PATH="$SHOP/browsers" bash -c \
    "cd '$SHOP/backend' && .venv/bin/python -m sparrow.preflight workshop"; then
  die "the workshop was not started: fix the MISSING lines above and run this again"
fi
if has_systemd; then
  # All sites together, so the office always has room to answer.
  systemctl set-property "user-$(id -u "$RUNS").slice" MemoryMax=5G MemorySwapMax=0 TasksMax=4000
  systemctl daemon-reload
  systemctl enable -q sparrow-workshop
  systemctl restart sparrow-workshop
  [ -z "$OFFICE_READY" ] || systemctl restart sparrow-office
  sleep 12
  systemctl is-active -q sparrow-workshop || die "the workshop did not start: journalctl -u sparrow-workshop -n 50"
  journalctl -u sparrow-workshop -n 80 --no-pager | grep -i "isolation" || true
fi
[ -n "$OFFICE_READY" ] || die "the workshop is ready; the office still needs what is listed as MISSING above"
say "Both halves are ready on $IP. Every isolation line above must say: blocked"
