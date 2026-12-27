#!/usr/bin/env bash
# The Azure side of Sparrow with one container per project. Run on your own
# computer, in the repo, signed in with `az login`. Running it again changes only what
# is different, and has the server build the room image from your last commit.
#
#   REGION=<region> MY_IP=<your address> LOOK=1 deploy/azure/setup.sh    only shows what it would make
#   REGION=<region> MY_IP=<your address> ALERT_EMAIL=<yours> deploy/azure/setup.sh
#
# What it makes is in main.bicep. No password is shown: each goes straight to
# where it is used. RUNNING.md 6.10 has the rest of the steps.
set -euo pipefail
export MSYS_NO_PATHCONV=1       # Git Bash would rewrite Azure's /subscriptions/... names
umask 077
REGION="${REGION:?for example eastasia}"
MY_IP="${MY_IP:?your own public address, the only one SSH will accept}"
GROUP="${GROUP:-sparrow}"
BUDGET="${BUDGET:-17}"          # US dollars a month: a $100 credit over six months
KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519.pub}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
say() { printf '\n==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
native() { if command -v cygpath >/dev/null; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

[[ "$MY_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || die "MY_IP must be one IPv4 address"
[[ "$GROUP" =~ ^[a-z][a-z0-9-]{1,20}$ ]] || die "GROUP: small letters, digits and - only"
[[ "$BUDGET" =~ ^[0-9]+$ ]] || die "BUDGET must be a whole number of dollars"
command -v az >/dev/null || die "install the Azure CLI first"
[ -f "$KEY" ] || die "no SSH key at $KEY; make one with: ssh-keygen -t ed25519"
SUB="$(az account show --query id -o tsv | tr -d '\r')" || die "first: az login"
echo "Subscription: $(az account show --query name -o tsv)"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
VM="/subscriptions/$SUB/resourceGroups/$GROUP/providers/Microsoft.Compute/virtualMachines/$GROUP"
TRY=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)
on_server() { ssh -n "${TRY[@]}" "azureuser@$1" "$2"; }
wait_for() {
  for _ in $(seq 20); do on_server "$1" true 2>/dev/null && return; sleep 6; done
  die "the server does not answer SSH; is MY_IP right?"
}

parameters() {   # $1 = the front door's principal, $2 = the database's password
  FRONT="$1" PASSWORD="$2" REGION="$REGION" DB_REGION="${DB_REGION:-$REGION}" GROUP="$GROUP" MY_IP="$MY_IP" \
    SIZE="${SIZE:-Standard_B2als_v2}" TIER="${REGISTRY_TIER:-Standard}" SSH_PUBLIC="$(cat "$KEY")" \
    node -e 'const e = process.env, all = { location: e.REGION, databaseLocation: e.DB_REGION, group: e.GROUP,
      myIp: e.MY_IP, vmSize: e.SIZE, registryTier: e.TIER, sshKey: e.SSH_PUBLIC.trim(),
      frontDoorPrincipal: e.FRONT, databasePassword: e.PASSWORD };
      console.log(JSON.stringify({ "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
        contentVersion: "1.0.0.0", parameters: Object.fromEntries(Object.entries(all).map(([k, value]) => [k, { value }])) }))' \
    > "$TMP/parameters.json"
}
FILES=(--location "$REGION" --template-file "$(native "$HERE/deploy/azure/main.bicep")"
       --parameters "@$(native "$TMP/parameters.json")")

if [ -n "${LOOK:-}" ]; then
  parameters "" ""
  az deployment sub what-if "${FILES[@]}"
  exit 0
fi

say "Services this subscription must know"
for service in App Compute ContainerRegistry DBforPostgreSQL Network; do
  az provider register -n "Microsoft.$service" --wait -o none
done

say "An account for the front door"
# A school's or company's directory may forbid this. All else still works; without
# it nothing can wake the server but you.
FRONT=""
APP="$(az ad app list --display-name "$GROUP-front" --query '[0].appId' -o tsv 2>/dev/null | tr -d '\r' || true)"
[ -n "$APP" ] || APP="$(az ad app create --display-name "$GROUP-front" --query appId -o tsv 2>/dev/null | tr -d '\r' || true)"
if [ -n "$APP" ]; then
  FRONT="$(az ad sp list --filter "appId eq '$APP'" --query '[0].id' -o tsv 2>/dev/null | tr -d '\r' || true)"
  [ -n "$FRONT" ] || FRONT="$(az ad sp create --id "$APP" --query id -o tsv 2>/dev/null | tr -d '\r' || true)"
fi
if [ -n "$FRONT" ]; then echo "ready"; else echo "NOT DONE: this directory does not allow it"; fi

# Passwords are made once, and again only if the server does not have them.
NEW=1
if az vm show --ids "$VM" -o none 2>/dev/null; then
  az vm start --ids "$VM" -o none
  # SSH may still be shut to a new address of yours.
  az network nsg rule update -g "$GROUP" --nsg-name "$GROUP-nsg" -n ssh-from-me \
    --source-address-prefixes "$MY_IP/32" -o none
  IP="$(az vm show -d --ids "$VM" --query publicIps -o tsv | tr -d '\r')"
  wait_for "$IP"
  if on_server "$IP" "sudo grep -qs '^DATABASE_URL=.' /etc/sparrow/azure.env /srv/sparrow/backend/.env"; then NEW=""; fi
fi
PASSWORD=""
[ -z "$NEW" ] || PASSWORD="Sp-$(openssl rand -hex 24)"

say "The office, the database, and the place for rooms (about ten minutes the first time)"
parameters "$FRONT" "$PASSWORD"
az deployment sub create -n "$GROUP" "${FILES[@]}" -o none
rm -f "$TMP/parameters.json"
made() {
  local value
  value="$(az deployment sub show -n "$GROUP" --query "properties.outputs.$1.value" -o tsv | tr -d '\r')"
  [ -n "$value" ] || die "Azure did not say what it made ($1)"
  printf '%s' "$value"
}
IP="$(made ip)"
HOST="$(made host)"
DATABASE="$(made database)"
REGISTRY="$(made registry)"
SERVER="$(made registryServer)"
ENVIRONMENT="$(made environment)"
ROOMS="$(made roomsGroup)"

say "The room image"
IMAGE="$SERVER/sparrow-room:$(date -u +%Y%m%d-%H%M%S)"
# On the server, which is next to the store (room-image.sh). What git has, so no
# settings file can come along.
wait_for "$IP"
on_server "$IP" "sudo rm -rf /run/room-image /var/tmp/room && sudo install -d -m 700 /run/room-image /var/tmp/room"
git -C "$(native "$HERE")" -c core.autocrlf=false archive "${SOURCE_REF:-HEAD}" scaffold/package.json scaffold/pnpm-lock.yaml \
    scaffold/pnpm-workspace.yaml backend/pyproject.toml backend/uv.lock backend/README.md backend/src \
    deploy/room |
  ssh "${TRY[@]}" "azureuser@$IP" "sudo tar -x -C /var/tmp/room"
ssh "${TRY[@]}" "azureuser@$IP" "sudo sh -c 'cat > /run/room-image/build.sh'" < "$HERE/deploy/azure/room-image.sh"
az acr login -n "$REGISTRY" --expose-token --query accessToken -o tsv 2>/dev/null | tr -d '\r\n' |
  ssh "${TRY[@]}" "azureuser@$IP" "sudo sh -c 'umask 077; cat > /run/room-image/login'"
# Its own service: it goes on when this connection drops.
on_server "$IP" "sudo systemd-run -q --collect --unit=room-image bash /run/room-image/build.sh '$IMAGE' /var/tmp/room"
RESULT=""
for _ in $(seq 120); do
  sleep 15
  RESULT="$(on_server "$IP" "sudo cat /run/room-image/result 2>/dev/null" 2>/dev/null || true)"
  [ -z "$RESULT" ] || break
done
[ "$RESULT" = done ] || die "the room image was not made (${RESULT:-no answer in 30 minutes}): sudo journalctl -u room-image on the server"
echo "$IMAGE"

say "Settings, straight to the server (passwords are not shown)"
READER=""
# Its own step, not in rooms.bicep: deploying the login again erases its password.
HAS="$(az acr token show -n rooms -r "$REGISTRY" --query 'length(credentials.passwords || `[]`)' -o tsv 2>/dev/null | tr -d '\r' || true)"
[ -n "$HAS" ] || az acr token create -n rooms -r "$REGISTRY" --scope-map read-room --no-passwords true -o none
if [ -n "$NEW" ] || [ "${HAS:-0}" = 0 ]; then
  READER="$(az acr token credential generate -n rooms -r "$REGISTRY" --password1 \
    --query 'passwords[0].value' -o tsv 2>/dev/null | tr -d '\r')"
  [ -n "$READER" ] || die "the registry gave no password"
fi
{
  printf 'SPARROW_ROOMS=azure\nSPARROW_ROOM_IMAGE=%s\nSPARROW_ROOM_ENVIRONMENT=%s\nSPARROW_ROOM_REGION=%s\n' \
    "$IMAGE" "$ENVIRONMENT" "$REGION"
  printf 'SPARROW_OFFICE_PUBLIC_IP=%s\nSPARROW_ROOM_LLM_URL=https://%s/llm/v1\n' "$IP" "$HOST"
  [ -z "$READER" ] || printf 'SPARROW_ROOM_REGISTRY_USER=rooms\nSPARROW_ROOM_REGISTRY_PASSWORD=%s\n' "$READER"
  if [ -n "$NEW" ]; then
    printf 'DATABASE_URL=postgresql://sparrow:%s@%s:5432/sparrow?sslmode=require\n' "$PASSWORD" "$DATABASE"
  fi
} > "$TMP/settings"
wait_for "$IP"
# Added, not replaced: a password sent earlier may not have been picked up yet.
ssh "${TRY[@]}" "azureuser@$IP" \
  "sudo sh -c 'mkdir -p /etc/sparrow; umask 077; cat >> /etc/sparrow/azure.env'" < "$TMP/settings"
echo "sent"

say "The front door's password, straight into Cloudflare"
wrangler() { (cd "$HERE/cloudflare/front" && node node_modules/wrangler/bin/wrangler.js "$@"); }
if [ -z "$FRONT" ]; then
  echo "NOT DONE: there is no account for it (see above)"
elif ! LIST="$(wrangler secret list 2>/dev/null </dev/null)"; then
  echo "NOT DONE: deploy cloudflare/front first, then run this again"
elif [[ "$LIST" == *AZURE_CLIENT_SECRET* && -z "${NEW_FRONT_PASSWORD:-}" ]]; then
  echo "it has one (NEW_FRONT_PASSWORD=1 makes another; one lasts a year)"
else
  az ad app credential reset --id "$APP" --years 1 --query password -o tsv 2>/dev/null | tr -d '\r\n' |
    wrangler secret put AZURE_CLIENT_SECRET >/dev/null
  echo "saved; it works for one year"
fi

say "Azure's own budget, beside the messages on Discord"
if [ -z "${ALERT_EMAIL:-}" ]; then
  echo "NOT DONE: give ALERT_EMAIL"
else
  budget() {   # $1 = amount, in the account's own currency
  EMAIL="$ALERT_EMAIL" AMOUNT="$1" node -e 'const e = process.env, now = new Date();
    const first = (years) => new Date(Date.UTC(now.getUTCFullYear() + years, now.getUTCMonth(), 1)).toISOString();
    const at = (threshold, thresholdType) => ({ enabled: true, operator: "GreaterThanOrEqualTo", threshold, thresholdType, contactEmails: [e.EMAIL] });
    console.log(JSON.stringify({ properties: { category: "Cost", amount: Number(e.AMOUNT), timeGrain: "Monthly",
      timePeriod: { startDate: first(0), endDate: first(1) },
      notifications: { half: at(50, "Actual"), most: at(80, "Actual"), all: at(100, "Actual"), soon: at(100, "Forecasted") } } }))' > "$TMP/budget.json"
  az rest --method put --url "$URL" --body "@$(native "$TMP/budget.json")" -o none
  }
  # A budget has no currency of its own: 17 on an account in rupees is 17 rupees.
  # Azure's price list gives the rate.
  rate() {
    local list="https://prices.azure.com/api/retail/prices?\$filter=armRegionName%20eq%20'eastasia'%20and%20armSkuName%20eq%20'Standard_B2als_v2'%20and%20priceType%20eq%20'Consumption'"
    { curl -fsS "$list&currencyCode='USD'"; echo; curl -fsS "$list&currencyCode='$1'"; } | node -e '
      const [usd, own] = require("fs").readFileSync(0, "utf8").trim().split("\n").map((l) => JSON.parse(l).Items);
      const a = usd.find((i) => i.retailPrice > 0), b = own.find((i) => i.meterId === a.meterId && i.type === a.type && i.productName === a.productName && i.skuName === a.skuName);
      console.log(b.retailPrice / a.retailPrice)'
  }
  URL="https://management.azure.com/subscriptions/$SUB/providers/Microsoft.Consumption/budgets/$GROUP?api-version=2023-11-01"
  if az rest --method get --url "$URL" -o none 2>/dev/null; then
    echo "there is one already (change it in the portal: Cost Management, Budgets)"
  elif budget "$BUDGET"; then
    UNIT="$(az rest --method get --url "$URL" --query properties.currentSpend.unit -o tsv | tr -d '\r')"
    AMOUNT="$BUDGET"
    if [ -n "$UNIT" ] && [ "$UNIT" != USD ]; then
      RATE="$(rate "$UNIT")" || die "no exchange rate for $UNIT; set the budget in the portal"
      AMOUNT="$(node -p "Math.round($BUDGET * $RATE)")"
      budget "$AMOUNT"
    fi
    echo "emails at 50, 80 and 100% of $AMOUNT ${UNIT:-USD} (\$$BUDGET) a month. It warns; it stops nothing."
  else
    echo "NOT DONE: Azure refused, as it may for a student subscription. Discord still warns."
  fi
fi

say "Next"
cat <<NEXT
On the server (ssh azureuser@$IP), the first time:
  sudo git clone <repo> /srv/sparrow
then, now and after every run of this script:
  sudo /srv/sparrow/deploy/setup-rooms.sh

In cloudflare/front/wrangler.jsonc (names, not passwords):
  AZURE_TENANT  $(az account show --query tenantId -o tsv)
  AZURE_CLIENT  ${APP:-none yet}
  AZURE_VM      $VM
  AZURE_ROOMS   $ROOMS
NEXT
