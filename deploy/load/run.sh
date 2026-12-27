#!/usr/bin/env bash
# How many people can one office serve? The real office, gateway and database; a
# pretend AI, picture maker and rooms. No key, no money. Needs Docker.
#
#   deploy/load/run.sh <material folder> <builders> <watchers> [rooms at once] [memory] [cpus]
#
# RUNNING.md, section 6.9, says how to make the material and read the answer.
set -euo pipefail
export MSYS_NO_PATHCONV=1
HERE="$(cd "$(dirname "$0")" && (pwd -W 2>/dev/null || pwd))"
REPO="$(cd "$HERE/../.." && (pwd -W 2>/dev/null || pwd))"
MATERIAL="$(cd "$1" && (pwd -W 2>/dev/null || pwd))"
BUILDERS="$2" WATCHERS="$3" ROOMS="${4:-5}" MEMORY="${5:-1g}" CPUS="${6:-2}"
PY=/srv/backend/.venv/bin/python
SOURCE=(-v "$REPO/backend/src:/srv/backend/src:ro" -v "$HERE:/load:ro" -v "$MATERIAL:/material:ro" -v sparrow-load-keys:/keys)

tidy() { docker rm -fv load-watch load-office load-world load-db >/dev/null 2>&1 || true
         docker volume rm sparrow-load-keys >/dev/null 2>&1 || true
         docker network rm sparrow-load >/dev/null 2>&1 || true; }
tidy; [ -n "${KEEP:-}" ] || trap tidy EXIT
docker network create sparrow-load >/dev/null
docker run --rm "${SOURCE[@]}" --entrypoint "$PY" sparrow-room -c "
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization as s
k = rsa.generate_private_key(65537, 2048)
open('/keys/private.pem','wb').write(k.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
open('/keys/public.pem','wb').write(k.public_key().public_bytes(s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo))"

docker run -d --name load-db --network sparrow-load --memory 2g --cpus 1 -e POSTGRES_PASSWORD=load -e POSTGRES_DB=load \
  postgres:15-alpine -c max_connections=50 >/dev/null          # an Azure B1ms: 1 CPU, 2 GB, 50 connections
docker run -d --name load-world --network sparrow-load --network-alias world "${SOURCE[@]}" -w /load \
  -e MATERIAL=/material -e SPEED="${SPEED:-4}" --entrypoint "$PY" sparrow-room \
  -m uvicorn world:app --host 0.0.0.0 --port 9000 --log-level warning >/dev/null
sleep 6
docker run -d --name load-office --network sparrow-load --network-alias office --memory "$MEMORY" --memory-swap "$MEMORY" \
  --cpus "$CPUS" "${SOURCE[@]}" -v "$REPO/scaffold:/scaffold:ro" -w /load \
  -e WORLD=http://world:9000 -e LOAD_PUBLIC_KEY=/keys/public.pem -e LOAD_PRIVATE_KEY=/keys/private.pem \
  -e AUTH0_DOMAIN=load.test -e AUTH0_AUDIENCE=load -e SPARROW_ANYONE_BUILDS=1 \
  -e DATABASE_URL=postgresql://postgres:load@load-db/load -e GATEWAY_SECRET=load-load-load-load-load-load-load-load \
  -e SPARROW_PROVIDER=openai -e OPENAI_API_KEY=pretend -e OPENAI_BASE_URL=http://world:9000/v1 -e BACKUP_LLM=off \
  -e SPARROW_VAULT_URL=http://world:9000 -e SPARROW_VAULT_SECRET="$(printf 'load%.0s' $(seq 20))" \
  -e MALLOC_ARENA_MAX="${ARENAS:-2}" -e TRACE="${TRACE:-}" -e PROFILE="${PROFILE:-}" \
  -e SPARROW_ROOMS=docker -e SPARROW_MAX_ROOMS="$ROOMS" -e SPARROW_ROOM_LLM_URL=http://office:8001/llm/v1 \
  -e SPARROW_DAILY_SPEND_USD=0 -e SPARROW_TOTAL_DAILY_SPEND_USD=0 -e SPARROW_DAILY_IMAGES=0 -e SPARROW_TOTAL_DAILY_IMAGES=0 -e SPARROW_DAILY_VIDEOS=0 -e SPARROW_TOTAL_DAILY_VIDEOS=0 \
  --entrypoint bash sparrow-room -c "
    rm -rf /srv/scaffold && mkdir /srv/scaffold && tar -C /scaffold --exclude=./node_modules --exclude=./.next --exclude=./out -cf - . | tar -C /srv/scaffold -xf -
    $PY -m uvicorn sparrow.gateway:app --host 0.0.0.0 --port 8001 --log-level warning & exec $PY office.py" >/dev/null
docker exec load-office bash -c "for i in \$(seq 60); do $PY -c 'import httpx;httpx.get(\"http://127.0.0.1:8000/health\");httpx.get(\"http://127.0.0.1:8001/health\")' 2>/dev/null && exit; sleep 1; done; exit 1" \
  || { docker logs load-office | tail -30; exit 1; }

# Memory that cannot be given back, processor time, and threads, every 5 seconds.
docker exec -d load-office bash -c 'while sleep 5; do
  echo "$(date +%s) $(awk "\$1==\"anon\"{print \$2}" /sys/fs/cgroup/memory.stat) $(awk "\$1==\"usage_usec\"{print \$2}" /sys/fs/cgroup/cpu.stat) $(cat /proc/[0-9]*/status | awk "/^Threads/{n+=\$2} END{print n}")"
  ps -eo rss=,args= --sort=-rss | head -2 | cut -c1-90 >> /tmp/who.txt; done > /tmp/watch.txt'
sleep 6
code=0
docker run --rm --name load-watch --network container:load-office "${SOURCE[@]}" -e LOAD_PRIVATE_KEY=/keys/private.pem \
  --entrypoint "$PY" sparrow-room /load/drive.py "$BUILDERS" "$WATCHERS" "${LIMIT:-3600}" || code=$?
docker exec load-office awk -v n="$BUILDERS" 'NR==1{c0=$3;t0=$1;idle=$2} {if($2>m)m=$2; if($4>h)h=$4; if(NR>1){u=($3-c)/1e6/($1-t+0.001); if(u>p)p=u}; c=$3;t=$1}
  END{printf "OFFICE memory %d MB at rest, %d MB at most; processor %.0f s for each build, %.2f CPUs on average, %.2f at most; %d threads at most\n", idle/1e6, m/1e6, (c-c0)/1e6/n, (c-c0)/1e6/(t-t0), p, h}' /tmp/watch.txt || true
docker exec load-office cat /sys/fs/cgroup/memory.events | tr '\n' ' '; echo
docker exec load-office sh -c "sort -rn /tmp/who.txt | awk '{k=/gateway/?\"gateway\":\"office\"; if(!s[k]++) print k, int(\$1/1000) \" MB at most\"}'" || true
docker exec load-office "$PY" -c "import httpx;print('WORLD', httpx.get('http://world:9000/counts').text)"
docker logs load-office 2>&1 | grep -iE "error|exception|Traceback" | sort | uniq -c | sort -rn | head -12
docker logs load-office 2>&1 | grep -E "TRACE|PROFILE" || true
docker logs load-world 2>&1 | grep -v "^INFO" | sort | uniq -c | sort -rn | head -5
exit $code
