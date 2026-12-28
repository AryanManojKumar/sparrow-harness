# Shared by setup-office.sh and setup-workshop.sh. Sourced, not run.
# Every step checks before it acts, so running a setup script again is safe:
# it is also how you update a server (pull as the sparrow user, run it again).

HOME_DIR=/srv/sparrow            # the systemd units name this path
APP_USER=sparrow
PNPM="pnpm@11.22.0"              # the version both lockfiles were made with
export DEBIAN_FRONTEND=noninteractive

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
as_app() { sudo -u "$APP_USER" -H bash -c "cd '$HOME_DIR' && $1"; }
has_systemd() { [ -d /run/systemd/system ]; }

require_server() {
  [ "$(id -u)" -eq 0 ] || die "run with sudo"
  [ -r /etc/os-release ] && . /etc/os-release
  [ "${ID:-}" = ubuntu ] || die "written for Ubuntu 24.04; this is ${PRETTY_NAME:-unknown}"
  [ "$REPO" = "$HOME_DIR" ] || die "clone the repo to $HOME_DIR (this copy is in $REPO)"
}

# An address given on the command line is remembered for the next run.
is_ip() { [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; }
load_addresses() {
  mkdir -p /etc/sparrow
  local given_office="${OFFICE_PRIVATE_IP:-}" given_workshop="${WORKSHOP_PRIVATE_IP:-}"
  # shellcheck disable=SC1091
  [ -r /etc/sparrow/addresses.env ] && . /etc/sparrow/addresses.env
  OFFICE_PRIVATE_IP="${given_office:-${OFFICE_PRIVATE_IP:-}}"
  WORKSHOP_PRIVATE_IP="${given_workshop:-${WORKSHOP_PRIVATE_IP:-}}"
  is_ip "$OFFICE_PRIVATE_IP" && is_ip "$WORKSHOP_PRIVATE_IP" || die \
"give both private addresses the first time:
  sudo OFFICE_PRIVATE_IP=10.0.0.2 WORKSHOP_PRIVATE_IP=10.0.0.3 $0"
  printf 'OFFICE_PRIVATE_IP=%s\nWORKSHOP_PRIVATE_IP=%s\n' \
    "$OFFICE_PRIVATE_IP" "$WORKSHOP_PRIVATE_IP" > /etc/sparrow/addresses.env
}

install_packages() {
  say "System programs"
  apt-get update -q
  apt-get install -y -q sudo ca-certificates curl git ffmpeg iptables iptables-persistent \
    logrotate "$@"
  # Ubuntu's own Node is too old for Next 16.
  local major
  major="$(node --version 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/' || true)"
  if [ "${major:-0}" -lt 22 ]; then
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
    apt-get install -y -q nodejs
  fi
  # Ubuntu installs its security updates by itself, soon after a start when it
  # missed them asleep, and then restarts whatever uses them: twice in ten
  # seconds on 2026-12-28, which would have ended a build. These take the
  # updates at their next start instead.
  mkdir -p /etc/needrestart/conf.d
  echo '$nrconf{override_rc}{qr(^(sparrow-|caddy))} = 0;' > /etc/needrestart/conf.d/sparrow.conf
}

create_user() {
  id "$APP_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$APP_USER"
  chown -R "$APP_USER:$APP_USER" "$HOME_DIR"
  # Nobody else on the machine may look inside: projects, logs, settings.
  chmod 750 "$HOME_DIR" "/home/$APP_USER"
  [ -x "/home/$APP_USER/.local/bin/uv" ] || {
    say "uv (Python and its libraries)"
    as_app 'curl -LsSf https://astral.sh/uv/install.sh | sh'
  }
}

# Ubuntu 24.04 stops ordinary users creating sandboxes, which is what a jail is,
# and what Chromium's own protection is made of. Both servers need them.
allow_sandboxes() {
  if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then
    echo 'kernel.apparmor_restrict_unprivileged_userns=0' > /etc/sysctl.d/99-sparrow-jails.conf
    sysctl -q -p /etc/sysctl.d/99-sparrow-jails.conf
  fi
}

# $1 = extra arguments for `uv sync`. Exact versions, from uv.lock.
install_libraries() {
  say "Python libraries"
  as_app "cd backend && ~/.local/bin/uv sync --frozen $1"
}
install_python() {
  install_libraries "$1"
  as_app "cd backend && .venv/bin/playwright install chromium"
  "$HOME_DIR/backend/.venv/bin/playwright" install-deps chromium
}

# Let one machine reach one port here, and nobody else. Oracle's Ubuntu images
# end INPUT with a REJECT, which the cloud's own firewall settings do not
# change — so without this the two servers cannot talk.
allow_only() {   # $1 = peer address, $2 = tcp port
  local chain=SPARROW-IN
  iptables -N "$chain" 2>/dev/null || iptables -F "$chain"
  iptables -A "$chain" -i lo -j ACCEPT
  iptables -A "$chain" -s "$1" -j ACCEPT
  iptables -A "$chain" -j DROP
  # First in INPUT, whatever a previous run or image left there.
  while iptables -D INPUT -p tcp --dport "$2" -j "$chain" 2>/dev/null; do :; done
  iptables -I INPUT 1 -p tcp --dport "$2" -j "$chain"
  netfilter-persistent save >/dev/null
  echo "port $2: only $1 may connect"
}

# A template with its hints removed: `KEY=   # hint` would be read as a value.
from_template() {   # $1 = template, $2 = target
  sed -E 's/^([A-Za-z_]+=)[[:space:]]*#.*$/\1/' "$1" > "$2"
  secure "$2"
}
secure() { chown "$APP_USER:$APP_USER" "$1"; chmod 600 "$1"; }

set_value() {   # $1 = file, $2 = name, $3 = value — no value ever printed
  local tmp; tmp="$(mktemp)"
  NAME="$2" VALUE="$3" awk 'BEGIN { n = ENVIRON["NAME"]; v = ENVIRON["VALUE"] }
    index($0, n "=") == 1 { if (!done) print n "=" v; done = 1; next } { print }
    END { if (!done) print n "=" v }' "$1" > "$tmp"
  cat "$tmp" > "$1"; rm -f "$tmp"
}

# The firewall runs as root at every start of the workshop, so it must not be a
# file the workshop's user could have changed.
install_firewall() {
  install -d -m 755 /usr/local/lib/sparrow
  install -m 755 "$HOME_DIR/deploy/workshop-firewall.sh" /usr/local/lib/sparrow/
}

install_units() {
  local unit
  for unit in "$@"; do cp "$HOME_DIR/deploy/systemd/$unit" /etc/systemd/system/; done
  if has_systemd; then systemctl daemon-reload; fi
}

# The office's two settings files, with their internal secrets already made.
make_settings() {
  ENV_FILE="$HOME_DIR/backend/.env"
  WEB_ENV="$HOME_DIR/frontend/.env.local"
  if [ ! -f "$ENV_FILE" ]; then
    from_template "$HOME_DIR/backend/.env.example" "$ENV_FILE"
    set_value "$ENV_FILE" GATEWAY_SECRET "$(openssl rand -hex 32)"
    set_value "$ENV_FILE" WORKSHOP_TOKEN "$(openssl rand -hex 32)"
    echo "created backend/.env (its two internal secrets are already generated)"
  fi
  if [ ! -f "$WEB_ENV" ]; then
    from_template "$HOME_DIR/frontend/.env.example" "$WEB_ENV"
    set_value "$WEB_ENV" AUTH0_SECRET "$(openssl rand -hex 32)"
    echo "created frontend/.env.local (its cookie secret is already generated)"
  fi
  secure "$ENV_FILE"; secure "$WEB_ENV"
}

build_website() {
  say "The website"
  as_app "cd frontend && npx -y $PNPM install --frozen-lockfile && npx -y $PNPM build"
}

# Start only what can work: a service missing a key would crash in a loop.
start_when_ready() {   # $1 = role, $2 = extra uv arguments, rest = units
  local role="$1" extra="$2"; shift 2
  say "Is everything in place?"
  if ! as_app "cd backend && ~/.local/bin/uv run --frozen $extra python -m sparrow.preflight $role"; then
    printf '\nNot started. Fix the MISSING lines above, then run this script again.\n'
    exit 1
  fi
  if ! has_systemd; then echo "no systemd here: services not started"; return; fi
  say "Services"
  systemctl enable -q "$@"
  systemctl restart "$@"
  sleep 8
  local unit failed=0
  for unit in "$@"; do
    printf '%-28s %s\n' "$unit" "$(systemctl is-active "$unit" || true)"
    systemctl is-active -q "$unit" || failed=1
  done
  [ "$failed" -eq 0 ] || die "a service did not start: journalctl -u <name> -n 50"
}
