#!/usr/bin/env bash
# Everything the OFFICE server needs, on a fresh Ubuntu 24.04 machine: the
# website (console), the API (office), the model gateway, and the watchdog.
#
#   sudo git clone <repo> /srv/sparrow
#   sudo OFFICE_PRIVATE_IP=10.0.0.2 WORKSHOP_PRIVATE_IP=10.0.0.3 /srv/sparrow/deploy/setup-office.sh
#
# The first run creates the two settings files and stops, listing what to fill
# in. Fill them in and run it again. To update later:
#   sudo -u sparrow git -C /srv/sparrow pull   and run it again.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=deploy/lib.sh
. "$REPO/deploy/lib.sh"

require_server
load_addresses
# bubblewrap: other people's websites are read inside a jail (sparrow/reader.py).
install_packages bubblewrap
allow_sandboxes
create_user
install_python ""

say "Settings"
make_settings
set_value "$ENV_FILE" WORKSHOP_URL "http://$WORKSHOP_PRIVATE_IP:8100"
set_value "$ENV_FILE" SPARROW_REQUIRE_ISOLATION 1
# The gateway listens on the private address only, so the watchdog must look there.
printf 'OFFICE_PRIVATE_IP=%s\nSPARROW_GATEWAY_URL=http://%s:8001\n' \
  "$OFFICE_PRIVATE_IP" "$OFFICE_PRIVATE_IP" > /etc/sparrow/office.env

build_website

say "Firewall, log rotation, service files"
allow_only "$WORKSHOP_PRIVATE_IP" 8001
as_app "mkdir -p logs projects"
install -m 644 "$HOME_DIR/deploy/logrotate/sparrow" /etc/logrotate.d/sparrow
install_units sparrow-gateway.service sparrow-office.service sparrow-console.service \
  sparrow-watchdog.service sparrow-watchdog.timer sparrow-sleeper.service sparrow-sleeper.timer

start_when_ready office "" sparrow-gateway.service sparrow-office.service \
  sparrow-console.service sparrow-watchdog.timer sparrow-sleeper.timer

say "Office server ready"
echo "The website answers on http://127.0.0.1:3000 only. Point the Cloudflare Tunnel there."
