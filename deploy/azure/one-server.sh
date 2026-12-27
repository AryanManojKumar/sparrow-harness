#!/usr/bin/env bash
# The Azure side of the one sleeping server. Run on your own computer, signed in
# with `az login`, in the repo. Running it again changes nothing that is right.
#
#   REGION=indiasouthcentral MY_IP=<your address> deploy/azure/one-server.sh
#
# Makes: a machine nobody can reach except you over SSH; an identity with which it
# can switch itself off; and an account with which the front door can start it,
# switch it off, and see whether it is on. Neither can do anything else, to
# anything else.
set -euo pipefail
export MSYS_NO_PATHCONV=1       # Git Bash would rewrite Azure's /subscriptions/… names
GROUP="${GROUP:-sparrow}"
VM="${VM:-sparrow}"
REGION="${REGION:?for example indiasouthcentral}"
SIZE="${SIZE:-Standard_D2as_v4}"
MY_IP="${MY_IP:?your own public address, the only one SSH will accept}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
say() { printf '\n==> %s\n' "$*"; }
[[ "$MY_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || { echo "MY_IP must be one IPv4 address"; exit 1; }

SUB="$(az account show --query id -o tsv)"
VM_ID="/subscriptions/$SUB/resourceGroups/$GROUP/providers/Microsoft.Compute/virtualMachines/$VM"

say "The machine"
az group create -n "$GROUP" -l "$REGION" -o none
if ! az vm show --ids "$VM_ID" -o none 2>/dev/null; then
  az network nsg create -g "$GROUP" -n "$VM-nsg" -o none
  az vm create -g "$GROUP" -n "$VM" --size "$SIZE" -o none \
    --image Canonical:ubuntu-24_04-lts:server:latest \
    --admin-username azureuser --generate-ssh-keys --authentication-type ssh \
    --public-ip-sku Standard --nsg "$VM-nsg" --os-disk-size-gb 64 --storage-sku StandardSSD_LRS
fi
# The website comes in through the Cloudflare Tunnel, which needs no open port.
az network nsg rule create -g "$GROUP" --nsg-name "$VM-nsg" -n ssh-from-me --priority 100 \
  --source-address-prefixes "$MY_IP/32" --destination-port-ranges 22 --access Allow --protocol Tcp -o none

role() {   # $1 = name, $2 = what it may do, as a JSON list
  local file; file="$(mktemp)"
  printf '{"Name":"%s","Description":"Sparrow: one machine","Actions":%s,"AssignableScopes":["/subscriptions/%s/resourceGroups/%s"]}' \
    "$1" "$2" "$SUB" "$GROUP" > "$file"
  local at; at="$(command -v cygpath >/dev/null && cygpath -w "$file" || echo "$file")"
  if [ -z "$(az role definition list -n "$1" --query '[0].name' -o tsv)" ]; then
    az role definition create --role-definition "@$at" -o none
    sleep 45                     # Azure needs a moment to know a new role
  fi
  rm -f "$file"
}
allow() {  # $1 = who, $2 = role
  az role assignment create --assignee-object-id "$1" --assignee-principal-type ServicePrincipal \
    --role "$2" --scope "$VM_ID" -o none
}

say "The machine may switch itself off"
role "Sparrow self off" '["Microsoft.Compute/virtualMachines/deallocate/action"]'
ME="$(az vm identity assign --ids "$VM_ID" --query systemAssignedIdentity -o tsv)"
[ -n "$ME" ] || ME="$(az vm show --ids "$VM_ID" --query identity.principalId -o tsv)"
allow "$ME" "Sparrow self off"

say "The front door may start it"
role "Sparrow front door" '["Microsoft.Compute/virtualMachines/start/action","Microsoft.Compute/virtualMachines/deallocate/action","Microsoft.Compute/virtualMachines/instanceView/read"]'
# A school's or company's directory may forbid this step; then someone who runs
# that directory has to allow it, or the subscription needs one of its own.
APP="$(az ad app list --display-name sparrow-front --query '[0].appId' -o tsv)"
[ -n "$APP" ] || APP="$(az ad app create --display-name sparrow-front --query appId -o tsv)"
SP="$(az ad sp list --filter "appId eq '$APP'" --query '[0].id' -o tsv)"
[ -n "$SP" ] || SP="$(az ad sp create --id "$APP" --query id -o tsv)"
allow "$SP" "Sparrow front door"

say "Its password, straight into the front door (never shown)"
if (cd "$HERE/cloudflare/front" && node node_modules/wrangler/bin/wrangler.js secret list >/dev/null 2>&1); then
  az ad app credential reset --id "$APP" --years 1 --query password -o tsv 2>/dev/null | tr -d '\r\n' |
    (cd "$HERE/cloudflare/front" && node node_modules/wrangler/bin/wrangler.js secret put AZURE_CLIENT_SECRET >/dev/null)
  echo "saved; it works for one year, then run this again"
else
  echo "NOT DONE: deploy cloudflare/front first, then run this again"
fi

say "Put these in cloudflare/front/wrangler.jsonc (they are names, not passwords)"
printf 'AZURE_TENANT  %s\nAZURE_CLIENT  %s\nAZURE_VM      %s\n' "$(az account show --query tenantId -o tsv)" "$APP" "$VM_ID"
printf '\nSSH: azureuser@%s\n' "$(az vm show -d --ids "$VM_ID" --query publicIps -o tsv)"
