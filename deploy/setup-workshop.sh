#!/usr/bin/env bash
# Everything the WORKSHOP server needs, on a fresh Ubuntu 24.04 machine. It runs
# model-written code in jails, so it gets no provider keys — only the token the
# office presents.
#
#   sudo git clone <repo> /srv/sparrow
#   sudo OFFICE_PRIVATE_IP=10.0.0.2 WORKSHOP_PRIVATE_IP=10.0.0.3 /srv/sparrow/deploy/setup-workshop.sh
#
# The first run stops and asks for WORKSHOP_TOKEN: copy it from the office's
# backend/.env into backend/workshop.env here, then run it again.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=deploy/lib.sh
. "$REPO/deploy/lib.sh"

require_server
load_addresses
install_packages bubblewrap

# Ubuntu 24.04 stops ordinary users creating sandboxes, which is what a jail is.
# This machine exists to run them.
if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then
  echo 'kernel.apparmor_restrict_unprivileged_userns=0' > /etc/sysctl.d/99-sparrow-jails.conf
  sysctl -q -p /etc/sysctl.d/99-sparrow-jails.conf
fi

create_user
# Each jail is held to a memory limit by the user's own systemd, which has to run
# without anyone signed in (backend/src/sparrow/workshop/resources.py).
if has_systemd; then loginctl enable-linger "$APP_USER"; fi
install_python "--extra workshop"

say "The libraries every generated site shares"
as_app "cd scaffold && npx -y $PNPM install --frozen-lockfile"

say "Settings"
ENV_FILE="$HOME_DIR/backend/workshop.env"
[ -f "$ENV_FILE" ] || printf 'WORKSHOP_TOKEN=\n' > "$ENV_FILE"
secure "$ENV_FILE"
set_value "$ENV_FILE" WORKSHOP_ROOT "$HOME_DIR/workshop-data"
set_value "$ENV_FILE" WORKSHOP_LLM_URL "http://$OFFICE_PRIVATE_IP:8001/llm/v1"
# Checked from inside a jail at every start: the office's SSH and API stay shut.
set_value "$ENV_FILE" WORKSHOP_FORBIDDEN "$OFFICE_PRIVATE_IP:22,$OFFICE_PRIVATE_IP:8000"
printf 'GATEWAY_IP=%s\n' "$OFFICE_PRIVATE_IP" > /etc/sparrow/firewall.env

say "Firewall and service file"
as_app "mkdir -p workshop-data"
allow_only "$OFFICE_PRIVATE_IP" 8100
install_units sparrow-workshop.service

start_when_ready workshop "--extra workshop" sparrow-workshop.service

say "Workshop server ready"
if has_systemd; then
  journalctl -u sparrow-workshop -n 60 --no-pager | grep -i "isolation" || true
fi
echo "Every isolation line above must say: blocked"
