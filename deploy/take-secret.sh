#!/usr/bin/env bash
# The server's half of cloudflare/make-secret.mjs, which runs this over SSH:
# reads one password from standard input into backend/.env. Never prints it.
#
#   take-secret.sh vault|front [--check]
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
[ "$(id -u)" -eq 0 ] || die "run with sudo"
ENV_FILE="$HOME_DIR/backend/.env"
[ -f "$ENV_FILE" ] || die "set this server up first (deploy/setup-one.sh)"

case "${1:-}" in
  vault) NAME=SPARROW_VAULT_SECRET ;;
  front) NAME=SPARROW_FRONT_SECRET ;;
  *) die "use: take-secret.sh vault|front [--check]" ;;
esac

# The vault's password is read when the services start, and a restart would stop
# whatever is being built.
needs_restart() { [ "$1" = vault ] && has_systemd && systemctl is-active -q sparrow-office; }
if needs_restart "$1" && ! curl -fsS --max-time 5 http://127.0.0.1:8000/activity | grep -q '"busy":false'; then
  die "a site is being built (or the office does not answer); try again when it is done"
fi
[ "${2:-}" != --check ] || exit 0

IFS= read -r -n 200 SECRET || true
[[ "$SECRET" =~ ^[0-9a-f]{64}$ ]] || die "that is not a password made by make-secret.mjs"
set_value "$ENV_FILE" "$NAME" "$SECRET"
if needs_restart "$1"; then systemctl restart sparrow-gateway sparrow-office; fi
echo saved
