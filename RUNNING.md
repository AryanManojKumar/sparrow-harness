# Running Sparrow — setup, run, deploy

> How to get the whole harness running from a fresh checkout, on a Mac or on Linux, and how
> to put it on a server as a demo. Written from an actual setup on an Apple Silicon MacBook
> (2026-11-16), including every error hit along the way.
> For *what* the system is and *why* it is shaped this way, read `OVERVIEW.md` first, then
> `CLAUDE.md`. For the HTTP API, `backend/API.md`.

---

## 1. What actually runs

Four processes. Three are Python (FastAPI/uvicorn) in `backend/`, one is the Next.js console.

```
 browser ──► FRONTEND  :3000   Next.js console (frontend/) — Auth0 sign-in, session cookie
   cookie       │
                ▼  /api/* forwarded server-side, Bearer <the user's Auth0 access token>
             OFFICE    :8000   sparrow.api — the pipeline, blackboards, provider keys
                │
                ▼  Bearer WORKSHOP_TOKEN
             WORKSHOP  :8100   sparrow.workshop.app — the ONLY place model-written code
                │                runs: the agent (DeepSeek Harness) and `next build`,
                │                each inside a bubblewrap (bwrap) jail
                ▼  per-project signed token
             GATEWAY   :8001   sparrow.gateway — swaps the agent's token for the real
                                 provider key; the workshop never holds a key
```

Why three backend processes instead of one: the office holds everything worth stealing
(keys, every project's blackboard). The workshop runs code a model wrote. If the agent
escapes its jail it should find other websites, not keys. The gateway is a separate
listener because, when it was mounted inside the office, an agent in the jail could read
every project with one `curl` (measured). Full reasoning: docstrings at the top of
`backend/src/sparrow/workshop/__init__.py`, `gateway.py`, `workshop/jail.py`.

| Process | Needs | Reads config from |
|---|---|---|
| office | Python, Playwright Chromium, Node + pnpm, ffmpeg | `backend/.env` |
| gateway | Python | `backend/.env` |
| workshop | Python + DeepSeek Harness SDK, Node, **bwrap (Linux only)** | `backend/workshop.env` — deliberately NOT `.env` |
| frontend | Node + pnpm | `frontend/.env.local` — `SPARROW_API_URL`, `AUTH0_*` (§2.1) |

**The workshop only runs on Linux.** Every agent turn and every build starts with `bwrap`,
which does not exist on macOS, and there is no unjailed fallback (on purpose). On a Mac,
the backend runs inside a Linux VM — §4.

Since the default builder is the agent (`SPARROW_BUILDER=agent`), the BUILD stage runs in
the workshop too. **Without a working workshop, no new site gets built.** The older
section-by-section builder (`SPARROW_BUILDER=sections`) does not need it, but only runs on
your own machine with sign-in off.

State is plain files, not a database: `projects/<id>/` (blackboard, uploads, logs, a real
Next.js workspace) and `workshop-data/<id>/` (the workshop's copy, agent sessions, git
checkpoints). Both are gitignored. `CLAUDE.md` mentions Postgres and Redis — the code
does not use either yet.

---

## 2. Configuration

### `backend/.env` — office and gateway

Copy `backend/.env.example` to `backend/.env`. Never commit it (it is gitignored).

| Variable | Required | What it is |
|---|---|---|
| `SPARROW_PROVIDER` | yes | `azure`, `openai` or `anthropic`. **The studio/agent path only supports `azure` and `openai`** — the gateway refuses anthropic |
| `OPENAI_API_KEY` | if provider is openai | |
| `AZURE_APIM_KEY`, `AZURE_APIM_BASE_URL` | if provider is azure | |
| `ANTHROPIC_API_KEY` | if provider is anthropic | |
| `KIE_API_KEY` | for generated images | plus `KIE_IMAGE_MODEL`, `KIE_EDIT_MODEL` |
| `ELEVENLABS_API_KEY` | for generated video | optional; on a server leave it empty and use the vault |
| `SPARROW_VAULT_URL`, `SPARROW_VAULT_SECRET` | instead of the key above | the Cloudflare Worker that holds it (`cloudflare/README.md`) |
| `SPARROW_MAX_BUILDS` | no | sites built or edited at the same time, for all users; the rest wait. Default: no limit; `setup-one.sh` sets 1 |
| `SPARROW_SLEEP`, `SPARROW_SLEEP_AFTER_MIN` | no | `azure`: the machine switches itself off after this many quiet minutes (15), never during a build (§6.6) |
| `SPARROW_FRONT_URL`, `SPARROW_FRONT_SECRET` | with the above | the front door, told every minute that the machine is well |
| `GATEWAY_SECRET` | **yes** | 32+ random chars. Office signs agent tokens with it, gateway checks them. Generate: `openssl rand -hex 32` |
| `WORKSHOP_TOKEN` | **yes** | 24+ random chars. Office sends it on every call to the workshop. Generate: `openssl rand -base64 32` |
| `WORKSHOP_URL` | no | default `http://127.0.0.1:8100` |
| `SPARROW_BUILDER` | no | `agent` (default) or `sections`. `sections` builds in the office, next to the keys, so it only works with `SPARROW_AUTH=off`: with sign-in on the office refuses to start |
| `SPARROW_DAILY_SPEND_USD` | no | LLM dollars per user per rolling 24 h, default 15, `0` = off. Checked before work starts, never during |
| `SPARROW_TOTAL_DAILY_SPEND_USD` | no | the same for all users together, default 50 |
| `SPARROW_MONTHLY_SPEND_USD` | on a server | the same for all users in one calendar month (UTC). Empty: no limit |
| `SPARROW_EDIT_MAX_USD` | no | what one studio edit may cost before it is stopped and undone, default 15, `0` = off. For a stuck agent: real edits cost under $9. Builds have no such limit |
| `SPARROW_UNCAPPED_USERS` | no | Auth0 user ids (comma-separated) without the per-user limits; the totals still apply |
| `SPARROW_PREVIEW_URL` | on a server | where built sites are shown, each on `p-<key>.<this domain>` (§6.1). Default `http://localhost:3000` |
| `SPARROW_SHOWCASE` | for the landing page | sites anyone may open without signing in: `umbra-flats=<project id>,kettle-kiln=<project id>`. Unset: "Open the site" leads back to the landing page |
| `SPARROW_DAILY_IMAGES`, `SPARROW_DAILY_VIDEOS` | no | generated per user per rolling 24 h, default 40 and 4, `0` = off |
| `SPARROW_TOTAL_DAILY_IMAGES`, `SPARROW_TOTAL_DAILY_VIDEOS` | no | the same for all users together, default 150 and 15 |
| `SPARROW_MAX_PARALLEL_RUNS` | no | runs one user may have in flight, default 1; the same number of studio edits |

The office reads `.env` **once at start**. `--reload` watches code, not `.env` — restart
the office after changing it.

### `backend/workshop.env` — workshop only

Create it by hand. It must contain **no provider keys**: a workshop that can read them has
defeated the point of being separate.

| Variable | Required | What it is |
|---|---|---|
| `WORKSHOP_TOKEN` | **yes** | the **same value** as in `.env` |
| `WORKSHOP_DEPS` | yes in practice | a folder whose `node_modules` holds the scaffold's dependencies **built on Linux**. Mounted read-only into every jail as the site's `node_modules`. Default `scaffold/` |
| `WORKSHOP_LLM_URL` | no | default `http://127.0.0.1:8001/llm/v1` (the gateway) |
| `WORKSHOP_NODE` | no | Node install prefix; default: found from `which node` |
| `WORKSHOP_ROOT` | no | default `workshop-data/` at the repo root |
| `WORKSHOP_IDLE_SECONDS` | no | how long an idle agent stays warm, default 900 |

Quick way to create it from `.env`:

```bash
cd backend
grep '^WORKSHOP_TOKEN=' .env > workshop.env
```

### 2.1 Sign-in (Auth0)

The browser only ever talks to the console. The console signs the user in with Auth0 and
keeps the session in an encrypted, HttpOnly cookie; its server forwards every API call and
preview to the office with the user's access token. The office checks that token on every
request and decides which projects the user may see. Neither side holds a password.

**Local development without Auth0:** set `SPARROW_AUTH=off` in **both** `backend/.env` and
`frontend/.env.local`. No login, one operator who owns every project — how it worked before.
Never on a machine anyone else can reach.

**With Auth0** (free tier is enough), in the [Auth0 dashboard](https://manage.auth0.com):

1. **Applications → APIs → Create API.** Name `Sparrow`, identifier e.g.
   `https://api.sparrow.dev` (a name, not a URL that must resolve), signing RS256.
   In its **Settings**, turn on **Enable RBAC** and **Add Permissions in the Access Token**.
   In **Permissions**, add `build:sites` ("start runs and spend money").
   Under **Application Access**, allow user access.
2. **Applications → Create Application → Regular Web Application.** In its settings:
   - Allowed Callback URLs: `http://localhost:3000/auth/callback` (plus your demo domain's)
   - Allowed Logout URLs: `http://localhost:3000` (plus your demo domain)
   - **Advanced → Grant Types:** Authorization Code and **Refresh Token** on.
3. **Authentication → Social:** turn on Google and/or GitHub. Auth0's built-in dev keys work
   at once for testing (the login page warns while they are in use); for the public demo,
   give Google and GitHub your own client id and secret — both are free, and Google's
   needs a Google Cloud project but no billing account.
4. **User Management → Roles:** create `builder` with the `build:sites` permission, and
   assign it to yourself. Everyone else signs in as a viewer: they see only what is shared
   with them (`PATCH /v1/projects/{id}` with `{"public_read": true}`) and can start nothing.
   To let everyone who signs in build instead, set `SPARROW_ANYONE_BUILDS=on` (below); the
   role is then not needed.

Then:

| Where | Variable | Value |
|---|---|---|
| `backend/.env` | `AUTH0_DOMAIN` | your tenant, e.g. `sparrow.eu.auth0.com` |
| `backend/.env` | `AUTH0_AUDIENCE` | the API identifier from step 1 |
| `backend/.env` | `SPARROW_LEGACY_OWNER` | your own Auth0 user id (User Management → Users), so projects made before sign-in are yours. Unset, they belong to nobody |
| `backend/.env` | `SPARROW_ANYONE_BUILDS` | `on`: everyone who signs in may build. Empty: only accounts with `build:sites` |
| `backend/.env` | `SPARROW_BLOCKED_USERS` | Auth0 user ids, comma-separated, that may not build or change anything. They can still look |
| `frontend/.env.local` | `AUTH0_DOMAIN`, `AUTH0_AUDIENCE` | the same two values |
| `frontend/.env.local` | `AUTH0_CLIENT_ID`, `AUTH0_CLIENT_SECRET` | from the application in step 2. The secret goes only in this file |
| `frontend/.env.local` | `AUTH0_SECRET` | `openssl rand -hex 32` — encrypts the session cookie |
| `frontend/.env.local` | `APP_BASE_URL` | `http://localhost:3000`, or the demo's `https://` address |
| `frontend/.env.local` | `SPARROW_API_URL` | where the office listens, default `http://127.0.0.1:8000` |

`frontend/.env.example` and `backend/.env.example` list them all. With no Auth0 settings and
no `SPARROW_AUTH=off`, the office refuses every request (503): it fails closed, not open.

---

### 6.7 One container per project ("rooms")

Instead of one workshop for everybody, each project can have a container of its own that opens when there is work and is deleted when there is not (`backend/src/sparrow/rooms.py`). The office keeps every project in `rooms/`, and shows finished sites from there with no container running. Reference sites are read and design pictures drawn in the project's container too, so the office needs neither Chromium nor bubblewrap. A room starts opening as soon as a run does, and when the owner of a finished site begins to type a request, so that it is ready when the work arrives.

Try it on a laptop with Docker, with no key and no model:

```bash
docker build -f deploy/room/Dockerfile -t sparrow-room .
cd backend && uv run python ../deploy/room/check.py <a site's workspace folder> 3
```

| Setting in `backend/.env` | What it does |
|---|---|
| `SPARROW_ROOMS` | `docker`, `azure`, or empty for one shared workshop |
| `SPARROW_ROOM_LLM_URL` | where a room reaches the gateway, ending in `/llm/v1` |
| `SPARROW_MAX_ROOMS` | rooms open at once, for everybody (5) |
| `SPARROW_ROOM_IDLE_MIN` | minutes without use before a room is saved and deleted (5) |
| `SPARROW_ROOM_IMAGE`, `SPARROW_ROOM_CPU` | the image, and CPUs per room (2; on Azure memory is twice that in GB) |
| `SPARROW_ROOM_ENVIRONMENT`, `SPARROW_ROOM_REGION`, `SPARROW_OFFICE_PUBLIC_IP` | Azure only: the Container Apps environment's resource id, its region, and the one address a room answers |
| `SPARROW_ROOM_REGISTRY_USER`, `SPARROW_ROOM_REGISTRY_PASSWORD` | Azure only: a read-only login for a private image |

The Azure driver has not been run against Azure yet.

### 6.8 The database

Optional, and needed for the version with one container per project. With `DATABASE_URL` set, `backend/src/sparrow/db.py` keeps six small tables in Postgres and makes them by itself at the first start:

| Table | One row is |
|---|---|
| `users` | a person, by their Auth0 id |
| `projects` | a site: its owner, name, stage, and whether anybody may look at it |
| `jobs` | one build or edit: waiting, running, or how it ended. This is the line people wait in |
| `rooms` | one container: when it opened and when it closed |
| `spending` | one paid call: when, which project, what it cost |
| `imported` | how far each log file has been copied in |

Websites, pictures, keys and passwords are not in it, and the workshop never gets its address.

Try it on a laptop:

```bash
docker run -d --name sparrow-db -p 127.0.0.1:5432:5432 -e POSTGRES_PASSWORD=<choose one> -e POSTGRES_DB=sparrow postgres:15-alpine
# backend/.env:  DATABASE_URL=postgresql://postgres:<that password>@127.0.0.1:5432/sparrow
```

A database on another machine must end with `?sslmode=require`, or the check before the start (`python -m sparrow.preflight office`) refuses it.

- **Existing projects** are copied in at the first start. The folders and logs stay, as a second copy.
- **If the database goes away**, work carries on from the files, an alert is sent once, and Sparrow tries again about every 15 seconds. What was missed is added afterwards, and nothing is counted twice.
- **If the office restarts**, waiting builds go back in the line, and a build that was running carries on once if it is less than six hours old. An edit that was waiting or running is lost and must be asked for again.
- **Start afresh:** stop the office and gateway, empty the database, start them. It fills again from the files; the history of `jobs` and `rooms` is the only thing lost.

Its tests need an empty database that they may wipe: `TEST_DATABASE_URL=postgresql://... uv run pytest tests/test_db.py`. Without it they are skipped.

### 6.9 How many people it can serve

`deploy/load` runs the real office, gateway and database with a pretend AI, picture maker and containers, at the pace and with the file sizes of a real build. It needs Docker, no key, and costs nothing.

```bash
docker build -f deploy/room/Dockerfile -t sparrow-room .
cd backend && uv run python ../deploy/load/material.py <a finished project> <its workspace, built> <cache/sources/.../extract.pkl> /tmp/material && cd ..
SPEED=1 deploy/load/run.sh /tmp/material 40 100 40 4g      # builds, onlookers, rooms at once, memory
```

`SPEED=4` plays everything four times faster, and is four times the work. `PROFILE=1` prints what the time goes on, `TRACE=1` what the memory goes on.

Measured on 2026-12-26 on a laptop, the office and gateway held to 2 CPUs:

| | Builds at once | Others looking around | Memory | A page (typical / slowest 5%) |
|---|---|---|---|---|
| first version, `SPEED=4` | 5 | 20 | killed at 1 GB | |
| now, `SPEED=4` | 5 | 20 | 661 MB | 14 ms / 54 ms |
| now, real pace | 40 | 100 | 2.2 GB | 14 ms / 526 ms |

All 40 finished, in about 13 minutes each. A build costs the office 16 to 20 seconds of processor time. Not in these figures: the console (Next.js), the operating system, real containers, and the limits of the AI provider.

What it found, all fixed: every open tab held one of 40 threads (`api._tail`); every build opened its pictures six at a time (`memory.one_picture`); freed memory was never handed back (`memory.start`, and `MALLOC_ARENA_MAX` in the services).

## 3. Running on Linux (a dev box or a server)

Tested on Ubuntu (arm64). x86_64 is the same — DeepSeek Harness ships wheels for both.

### 3.1 System packages

```bash
sudo apt update
sudo apt install -y bubblewrap ffmpeg curl git ca-certificates
# on Windows, for the office: winget install Gyan.FFmpeg   (then reopen the terminal)

# Node 22 — Ubuntu's own nodejs is too old for Next 16
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt install -y nodejs
sudo npm install -g pnpm

# uv (Python manager; it installs the right Python itself)
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.profile
```

### 3.2 Check the jail works

```bash
bwrap --ro-bind / / --unshare-all true && echo "JAIL OK"
```

If it prints `setting up uid map: Permission denied`, Ubuntu (24.04+) is blocking
unprivileged sandboxes. Allow them:

```bash
echo 'kernel.apparmor_restrict_unprivileged_userns=0' | sudo tee /etc/sysctl.d/99-bwrap.conf
sudo sysctl --system
```

### 3.3 Python dependencies

```bash
cd backend
uv sync --extra workshop                       # --extra workshop = the DeepSeek Harness SDK
uv run playwright install --with-deps chromium # the browser the office studies references with
```

### 3.4 The shared site dependencies (`WORKSHOP_DEPS`)

Every generated site is a copy of `scaffold/`. Rather than install `node_modules` per site,
the workshop mounts one shared install into every jail. It must be built on the machine
that runs the workshop (Linux binaries for Next's compiler, Tailwind, lightningcss).

```bash
mkdir -p ~/sparrow-deps
cp scaffold/package.json scaffold/pnpm-lock.yaml scaffold/pnpm-workspace.yaml ~/sparrow-deps/
cd ~/sparrow-deps
npx -y pnpm@11.22.0 install --frozen-lockfile   # the scaffold pins pnpm 11.22.0
```

Then add to `backend/workshop.env`:

```
WORKSHOP_DEPS=/home/<you>/sparrow-deps
```

(If the workshop runs from a plain Linux checkout, `cd scaffold && pnpm install` and the
default `WORKSHOP_DEPS=scaffold/` also works. The separate folder is what keeps a Mac
checkout and a Linux VM from overwriting each other's `node_modules` — §4.)

### 3.5 Frontend dependencies

```bash
cd frontend && pnpm install
```

### 3.6 Start — four terminals, in this order

```bash
# 1 — gateway
cd backend && uv run uvicorn sparrow.gateway:app --port 8001

# 2 — workshop
cd backend && uv run --extra workshop uvicorn --factory sparrow.workshop.app:create_app --port 8100

# 3 — office  (API docs at http://localhost:8000/docs with SPARROW_AUTH=off or SPARROW_DOCS=1)
cd backend && uv run sparrow serve --port 8000 --reload

# 4 — frontend
cd frontend && pnpm dev          # http://localhost:3000
```

Check: `curl http://localhost:8000/health` → `{"status":"ok"}`.

---

## 4. Running on a Mac (what we actually did)

The Mac cannot run the workshop (no `bwrap`). So: **frontend on the Mac, the three backend
processes in a small Ubuntu VM** via OrbStack. The VM sees the Mac's files at the same
path (`/Users/<you>/...`), so you edit code in your IDE as normal and `--reload` picks it
up inside the VM.

```
 Mac:  browser ─► localhost:3000 (frontend, pnpm dev)
                       │  localhost:8000 (OrbStack forwards VM ports to the Mac)
 VM:   office :8000 ─► workshop :8100 (bwrap works here) ─► gateway :8001 ─► provider
```

The one trap: the Mac and the VM share the repo folder but need **different builds** of
the same dependencies (macOS vs Linux). So the VM keeps its own Python environment and its
own `node_modules` **in the VM's home folder**, never inside the repo.

### 4.1 Install OrbStack and create the VM (Mac terminal)

```bash
cd ~
brew install --cask orbstack
open -a OrbStack                 # finish the first-run prompts
orb create ubuntu sparrow        # an Ubuntu VM named "sparrow"
```

(OrbStack's first run may also create a default machine called `ubuntu`; it is unused —
`orb delete ubuntu` if you like.)

### 4.2 Inside the VM

Open a shell in it with `orb -m sparrow`, then:

1. Run **§3.1** (system packages) and **§3.2** (jail check). On OrbStack the jail worked
   without the AppArmor fix.
2. Keep the VM's Python environment out of the repo — **in `~/.profile`, not `~/.bashrc`**
   (Ubuntu's `.bashrc` returns early for non-interactive shells, so `orb -m sparrow bash -lc
   '…'` would never see it, and uv would rebuild the Mac's `backend/.venv` as Linux):

   ```bash
   echo 'export UV_PROJECT_ENVIRONMENT=$HOME/.venvs/sparrow' >> ~/.profile
   source ~/.profile
   ```
3. `cd /Users/<you>/…/sparrow-harness` and run **§3.3** (Python deps) and **§3.4**
   (shared site deps in `~/sparrow-deps`, then `WORKSHOP_DEPS` in `workshop.env`).

Do **not** run `pnpm install` for `frontend/` inside the VM — the frontend stays on the Mac.

### 4.3 Start (three Mac terminal tabs + one for the frontend)

```bash
orb -m sparrow bash -lc 'cd /Users/<you>/…/sparrow-harness/backend && uv run uvicorn sparrow.gateway:app --port 8001'
orb -m sparrow bash -lc 'cd /Users/<you>/…/sparrow-harness/backend && uv run --extra workshop uvicorn --factory sparrow.workshop.app:create_app --port 8100'
orb -m sparrow bash -lc 'cd /Users/<you>/…/sparrow-harness/backend && uv run sparrow serve --host 0.0.0.0 --port 8000 --reload'

# on the Mac itself:
cd frontend && pnpm dev
```

The office uses `--host 0.0.0.0` so the Mac can reach it; the VM is on OrbStack's private
network, not your Wi-Fi. The gateway and workshop stay on `127.0.0.1` — they only talk to
each other inside the VM.

If `curl http://localhost:8000/health` does not answer from the Mac, point the frontend
at the VM by name: `SPARROW_API_URL=http://sparrow.orb.local:8000 pnpm dev`.

---

## 5. A first run, end to end (no UI needed)

What we used to test the harness: a fictional cat café, three real reference sites, eleven
real photos. Through the console UI it is the same flow with buttons.

These talk to the office directly, so they need either `SPARROW_AUTH=off` on it, or a
token: add `-H "Authorization: Bearer $TOKEN"` to each, with an access token for the API
from Auth0 (the API's **Test** tab issues one).

```bash
API=http://localhost:8000

# 1. create — the brief, the reference sites, and (optionally) which one is primary
curl -X POST $API/v1/projects -H 'content-type: application/json' -d '{
  "project_id": "tabby-hours",
  "product_name": "Tabby Hours",
  "category": "Local service: cat café with adoptable rescue cats",
  "offering": "A cat café in Pune where guests book a 60-minute session …",
  "audience": "Young professionals and students in Pune aged 20-35 …",
  "tone": "Warm, playful and calm. Never cutesy baby-talk.",
  "primary_action": "Book a session",
  "secondary_action": "Meet the adoptable cats",
  "constraints": ["Do not invent prices, cat counts or adoption statistics"],
  "urls": ["https://crumbsandwhiskers.com", "https://www.cattownoakland.org", "https://www.meowparlour.com"],
  "main_reference": "https://crumbsandwhiskers.com"
}'

# 2. start a run to the next gate, then stream ITS events (the run's URL is in the
#    response). Stops at: design direction
run() { curl -s -X POST $API/v1/projects/tabby-hours/runs \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["links"]["events"])'; }
curl -N "$API$(run)"
curl $API/v1/projects/tabby-hours/gate               # three directions + specimen images
curl -X POST $API/v1/projects/tabby-hours/gate/answers -H 'content-type: application/json' -d '{"choice": 1}'

# 3. run on. Stops at: the material gate — per image slot, and per invented fact
curl -N "$API$(run)"
curl $API/v1/projects/tabby-hours/gate

# 4. upload your files FIRST, then answer the gate
curl -X PUT $API/v1/projects/tabby-hours/assets/hero-1 -F file=@photo.jpg
curl -X POST $API/v1/projects/tabby-hours/images -F file=@extra.jpg -F "caption=What is in the photo"
curl -X POST $API/v1/projects/tabby-hours/gate/answers -H 'content-type: application/json' -d '{
  "assets":  {"nav-logo": "wordmark", "hero-1": "upload", "owner-1": "upload", "…": "…"},
  "content": {"about-2": "a real fact that replaces a drafted one"}
}'

# 5. build + verify (30-45 min). Stops at: preview
curl -N "$API$(run)"
open $API/projects/tabby-hours/preview/            # the preview is not under /v1
```

Measured on that run: **$6.02** total (≈$1 references + design directions, ≈$5 agent build
+ one fix round), about 13 minutes of machine time from the material gate to the preview.

Rules the gates enforce (each is a `400` with a readable reason, not a silent default):

- every image slot must be answered; a **logo** is `upload` or `wordmark`, never `skip`
- `upload` needs the file put first
- facts are saved **before** images are checked — if the image part fails, resend only
  `assets`, or the fact ids come back as "no such content ask" (known issue, §7)

---

## 6. Deploying a demo (one Linux server)

Enough to send someone a link. Not multi-user — see `OVERVIEW.md` "What it would take to
deploy" for that.

**Server:** Ubuntu, 4 vCPU / 8 GB RAM, ~40 GB disk (each project is 300–770 MB). Do §3.1
to §3.5 on it as a normal user, with the repo cloned to e.g. `/srv/sparrow`.

### 6.1 One public port: the console

Only the console faces the internet. It signs people in (§2.1), and its server forwards
the API (`/api/…`) to the office on `127.0.0.1` with the user's token. The office is never routed to from outside — not its
API, not its docs.

```
https://demo.example.com/       → frontend  127.0.0.1:3000   (the console and /api)
https://*.demo-sites.example/   → frontend  127.0.0.1:3000   (built sites, nothing else)
                                  └──► office  127.0.0.1:8000   from the console's server only
```

`/etc/caddy/Caddyfile`:

```caddy
demo.example.com {
    reverse_proxy 127.0.0.1:3000 {
        flush_interval -1        # stream SSE progress immediately
    }
}
```

No basic auth in front: Auth0 is the login. In the Auth0 application, add
`https://demo.example.com/auth/callback` to the callback URLs and `https://demo.example.com`
to the logout URLs, and set `APP_BASE_URL=https://demo.example.com` in `frontend/.env.local`.

```bash
cd /srv/sparrow/frontend
pnpm build
```

**Built sites need a second domain.** Their code was written by a model for a stranger, so
it must not share an address with the console, where it could act as whoever is signed in.
Buy a cheap second domain, add a wildcard DNS record (`*.demo-sites.example`) pointing at
the same frontend, and set `SPARROW_PREVIEW_URL=https://demo-sites.example` in
`backend/.env`. A subdomain of the console's domain is not enough: a page there can set
cookies for the console. Pass the original `Host` through; it is how the two are told
apart. With Caddy, a wildcard certificate needs a DNS plugin; Cloudflare includes one.
A preview link opens that one site, read-only, for anyone who has it, for one to two days.

Behind Cloudflare Tunnel instead of Caddy, point the tunnel at `http://127.0.0.1:3000` and
open no ports at all.

### 6.2 Run the four processes as services

`/etc/systemd/system/sparrow-gateway.service` (the other three follow the same shape):

```ini
[Unit]
Description=Sparrow gateway
After=network.target

[Service]
User=sparrow
WorkingDirectory=/srv/sparrow/backend
ExecStart=/home/sparrow/.local/bin/uv run uvicorn sparrow.gateway:app --host 127.0.0.1 --port 8001
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

| Service | `ExecStart` |
|---|---|
| `sparrow-gateway` | `uv run uvicorn sparrow.gateway:app --host 127.0.0.1 --port 8001` |
| `sparrow-workshop` | `uv run --extra workshop uvicorn --factory sparrow.workshop.app:create_app --host 127.0.0.1 --port 8100` |
| `sparrow-office` | `uv run sparrow serve --host 127.0.0.1 --port 8000` (no `--reload` in production) |
| `sparrow-frontend` | `WorkingDirectory=/srv/sparrow/frontend`, `ExecStart=/usr/bin/pnpm start -H 127.0.0.1 -p 3000` |

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now sparrow-gateway sparrow-workshop sparrow-office sparrow-frontend caddy
journalctl -u sparrow-office -f          # logs
```

Everything binds to `127.0.0.1`; only Caddy faces the internet.

### 6.3 Firewall and money

```bash
sudo ufw allow 22 && sudo ufw allow 80 && sudo ufw allow 443 && sudo ufw enable
```

- Ports 8000, 8001, 8100 and 3000 must **not** be reachable from outside.
- **Set hard monthly budget caps in each provider's dashboard** (OpenAI / Azure / KIE). The
  code has a monthly cap (`SPARROW_MONTHLY_SPEND_USD`), but it counts only what it knows of; a full site is ~$6–13, so the provider cap is the
  real safety net. Use keys made for the demo, and rotate them afterwards.
- Leave `SPARROW_LOG_PROMPTS` empty, so prompts are not written to logs the API serves.

Limits in the code (`backend/API.md` → *Limits*): per-IP and per-user request budgets, one
run in flight per user (`SPARROW_MAX_PARALLEL_RUNS`), and daily LLM spending caps per user
(`SPARROW_DAILY_SPEND_USD`, $15) and for everyone together (`SPARROW_TOTAL_DAILY_SPEND_USD`,
$50), in `backend/.env`. They refuse new work and never stop a site being built.
Past a cap, a user may still finish one half-built site a day. The provider
caps above still matter: images and videos have no per-call price, so they are limited by
count (`SPARROW_DAILY_IMAGES` and friends), not in dollars.

With `SPARROW_ANYONE_BUILDS=on`, these limits are all that stands between a stranger and the
bill, so never set a daily cap to 0 (off) with it. The per-user cap does not stop one person
with several accounts; the total does. To stop one person, add their Auth0 user id to
`SPARROW_BLOCKED_USERS`; to stop everyone, clear `SPARROW_ANYONE_BUILDS`. Both are read when
the office starts, and that restart interrupts any site being built; its owner can continue it.

### 6.4 Before shipping a frontend change

Every commit that touches `frontend/` runs `pnpm check` (types, lint, format, tests)
through the git hook in `.githooks/pre-commit`. `pnpm install` in `frontend/` switches it
on for your clone; check with `git config core.hooksPath` (should print `.githooks`).

The console is also held to Lighthouse ≥ 98 (mobile and desktop) with zero layout shift,
and a first-load JavaScript budget. With the backend running:

```bash
cd frontend
pnpm perf          # ~4 min: production build, JS budget, Lighthouse medians; exit 1 on failure
```

`PERF_PROJECT=<id>` picks the project `/build` is measured on (default `tabby-hours`).
What it checks and why, and the mistakes that already cost points: `frontend/AGENTS.md`.

### 6.5 Two servers: office and workshop apart (recommended)

The workshop runs code a model wrote, and an agent that browses the internet. Keep it on
its own machine, so an escape from its jail finds **no keys, no projects but site copies,
and no way into the rest of your cloud**. Oracle's free tier allows this at $0: split the
ARM allowance into two VMs. Since June 2026 that allowance is **2 OCPU / 12 GB in total**
(it was 4 / 24), so each VM gets half of it. Builds have not been tried at this size yet:
run one real build before inviting anyone. Size the VMs to fit from the start, because
anything over the allowance may be shut down when the 30-day trial ends.

```
office   (1 OCPU / 6 GB): console :3000, office :8000 (loopback), gateway :8001 (private IP)
                          provider keys, Auth0 secret, projects/        ← Cloudflare Tunnel
workshop (1 OCPU / 6 GB): workshop :8100, bwrap jails, workshop-data/, ONE shared node_modules
                          no keys, no public IP
```

**Oracle console, before installing anything**

| Where | Setting | Why |
|---|---|---|
| Both instances → Instance metadata service | **Require IMDSv2 / disable legacy endpoints** | v1 answers a plain GET; v2 needs a header most injected `curl`s will not send |
| Identity → Dynamic groups / Policies | **No dynamic group or policy for the workshop instance** | Its instance identity can then do nothing, even if read |
| Workshop instance | **No public IP**; launch with no secrets in `user_data` (cloud-init) | Anyone who reaches the metadata service can read `user_data` |
| VCN network security groups | office → workshop **tcp 8100**; workshop → office **tcp 8001**; nothing else between them | The office reaches the workshop API; the workshop reaches only the gateway |

**Install.** One script per server does everything: system programs (`ffmpeg`, Node 22,
Chromium, `bwrap`), the locked libraries, the `sparrow` user, both firewalls, the services,
the watchdog and log rotation. On each fresh Ubuntu 24.04 machine:

```bash
sudo git clone <repo> /srv/sparrow
# on the office server
sudo OFFICE_PRIVATE_IP=10.0.0.2 WORKSHOP_PRIVATE_IP=10.0.0.3 /srv/sparrow/deploy/setup-office.sh
# on the workshop server
sudo OFFICE_PRIVATE_IP=10.0.0.2 WORKSHOP_PRIVATE_IP=10.0.0.3 /srv/sparrow/deploy/setup-workshop.sh
```

The first run installs, creates the settings files (mode 600) and stops with a list of what
is missing. Fill those in, then run the same script again; it starts the services only once
nothing required is missing:

| Server | File | You fill in |
|---|---|---|
| office | `backend/.env` | provider keys, `AUTH0_*`, `SPARROW_ALERT_WEBHOOK`. `GATEWAY_SECRET`, `WORKSHOP_TOKEN` and `WORKSHOP_URL` are already set |
| office | `frontend/.env.local` | `AUTH0_*`, `APP_BASE_URL=https://<your domain>`. `AUTH0_SECRET` is already set |
| workshop | `backend/workshop.env` | `WORKSHOP_TOKEN`, copied from the office's `backend/.env`. **Never copy any other line of it here** |

**Update** a server: `sudo -u sparrow git -C /srv/sparrow pull`, then run its script again
(the addresses are remembered). This restarts the services, so not while a site is building.

**Check** a server at any time, e.g. when something seems off:

```bash
sudo -u sparrow -i bash -c 'cd /srv/sparrow/backend && ~/.local/bin/uv run --frozen python -m sparrow.preflight office'
# on the workshop: uv run --frozen --extra workshop python -m sparrow.preflight workshop
```

The office runs the same check when it starts and sends anything missing to the alert channel.

`deploy/workshop-firewall.sh` applies to the `sparrow` user only: the internet stays open
(the agent browses and its plugins call out), while the metadata service and the private
network are refused, except the gateway port. DNS on Oracle lives at the metadata address,
so port 53 there stays allowed. The unit runs the script as root on every start, and
`WORKSHOP_REQUIRE_ISOLATION=1` makes the workshop **refuse to start** unless every forbidden
address is unreachable from inside a jail (`backend/src/sparrow/workshop/isolation.py`), so a
firewall that was lost or never applied fails loudly instead of silently.

**One site cannot take the whole machine.** Each project's jails are held to 3 GB of memory,
1,000 processes and 3 GB of disk (`backend/src/sparrow/workshop/resources.py`; a normal build
peaks at 0.8 GB). Past the memory limit the process that used the most is killed; past the disk
limit the edit is stopped and undone. This needs a systemd of the `sparrow` user's own, which
`setup-workshop.sh` turns on (`loginctl enable-linger sparrow`). On a server the workshop
**refuses to start** without it; the log line `workshop limits:` says what is in force. On a
laptop without it, the line says `OFF`.

**Ports.** The gateway listens on the office's private address and accepts only the workshop;
the workshop's port accepts only the office. The scripts set this on the machines, because
Oracle's Ubuntu images refuse incoming ports themselves, whatever the network security groups
say. The website listens on `127.0.0.1:3000` only: point the Cloudflare Tunnel there.

**Prove it** after the first start, from inside a jail on the workshop server:

```bash
sudo -u sparrow -i bash -c 'cd /srv/sparrow/backend && ~/.local/bin/uv run --extra workshop python -c "
from sparrow.workshop.config import WorkshopConfig; from sparrow.workshop import isolation
[print(f.line()) for f in isolation.check(WorkshopConfig.load())]"'
```

Every line must say `blocked`. Then run one site end to end: a build that finishes proves
the gateway is reachable and the internet is not cut off.

### 6.6 One server that sleeps (small budget)

For a small alpha on a fixed credit. Office and workshop share one 2 CPU / 8 GB machine, which is
off whenever nobody builds. What must always answer is on Cloudflare.

```
visitor ─► front door (Worker, always on): landing page, /start, "Preparing your workspace…"
              │  a person clicks: starts the machine, about a minute
              ▼
           one server: console, office, gateway  (user sparrow)
                       workshop                  (user sparrow-workshop: no keys, own firewall)
              │  stamped requests
              ▼
           vault (Worker): the ElevenLabs key, daily limits
```

**Safer or cheaper?** §6.5 is safer: here an escape from the jail *and* from its Linux user
through a hole in the kernel reaches the office's keys. The ElevenLabs key is out of reach
either way. Update the machine's kernel (`unattended-upgrades` is on in Ubuntu; it needs a
restart, which sleeping gives it).

**Set up**, in this order:

1. `REGION=indiasouthcentral MY_IP=<yours> deploy/azure/one-server.sh` on your computer.
2. On the server: `sudo git clone <repo> /srv/sparrow && sudo /srv/sparrow/deploy/setup-one.sh`.
   Fill in what it lists, run it again. Every isolation line must say `blocked`.
3. Cloudflare Tunnel on the server, both domains to `http://127.0.0.1:3000` (§6.1). Install it as
   a service, so it comes back after every sleep.
4. The vault, then the front door: `cloudflare/README.md`.

**When it sleeps.** 15 minutes after the last click, key or scroll in the console; an open tab
alone does not count. Never during a build or an edit. When the day's hours (`HOURS_DAY`) or the
month's (`HOURS_MONTH`) are used up, running builds finish and nothing new starts. The machine
switches itself off; if it goes silent, the front door does it after 40 minutes.

**Work on it in peace:** `sudo -u sparrow touch /srv/sparrow/logs/stay-awake` keeps it on for four
hours.

**Money.** A sleeping machine costs only its disk and its address (about $8 a month in all).
Check the first week's bill against `HOURS_MONTH`. Switching off *inside* the machine
(`shutdown`) keeps charging; only "Stopped (deallocated)" in the Azure portal is free.

**Update:** touch `stay-awake`, `sudo -u sparrow git -C /srv/sparrow pull`, run `setup-one.sh`
again, not while a site is building.

### 6.10 One container per project, on Azure

The version made to grow. The office sleeps when nobody builds, every project gets a container
while there is work, and what must always answer is on Cloudflare's free plan.

```
visitor ─► front door (Worker, always on) ─► office (one VM, sleeps): website, API, gateway
                    │                            │  makes and deletes        ▲ :443, signed token
                    │ deletes what is left       ▼                          │
                    └──────────────────────► rooms (one container per project; no keys)
           office ─► Postgres (its address only)      office ─► vault (Worker): ElevenLabs key
```

| On Azure | File | About, a month |
|---|---|---|
| office, 2 CPU / 4 GB, asleep most of the time | `deploy/azure/office.bicep` | $6 for its disk and address, plus about $0.04 for each hour it is on |
| Postgres B1ms, 32 GB | `database.bicep` | free for 12 months with Azure for Students |
| image store (Standard) | `rooms.bicep` | free for 12 months with Azure for Students, else set `REGISTRY_TIER=Basic` ($5) |
| rooms, 2 CPU / 4 GB each | made by the office | first 25 hours free, then about $0.22 an hour each |

These are estimates; check the first week's bill.

**Set up**, in this order:

1. On your computer: install the Azure CLI, `az login`. The server builds the room image from your last commit. Then look, then make it:
   `REGION=<region> MY_IP=<yours> LOOK=1 deploy/azure/setup.sh`, and the same without `LOOK=1`
   and with `ALERT_EMAIL=<yours>`. It prints the next steps.
2. On the server: `sudo git clone <repo> /srv/sparrow && sudo /srv/sparrow/deploy/setup-rooms.sh`.
   Fill in what it lists as MISSING, run it again.
3. Cloudflare Tunnel on the server, both domains to `http://127.0.0.1:3000` (§6.1), as a service.
4. The vault, then the front door: `cloudflare/README.md`. Put `AZURE_ROOMS` in `wrangler.jsonc`
   too. Then run `deploy/azure/setup.sh` once more: it gives the front door its password.
5. Build one site. While it builds the portal shows one container app in `sparrow-rooms`; about five
   minutes after the last use it is gone.

**Without a domain yet**, for you alone: skip steps 3 and 4, set `SPARROW_PRIVATE_TEST=on` in
`backend/.env`, leave `SPARROW_PREVIEW_URL` empty and `APP_BASE_URL=http://localhost:3000`, and open
the site through `ssh -L 3000:127.0.0.1:3000 azureuser@<server>` at `http://localhost:3000`. Nothing
puts the server to sleep then: `az vm deallocate` when you stop.

**Who may do what.** The office's identity may make and delete container apps in `sparrow-rooms` and
switch its own machine off. The front door's may start and stop that machine and delete container
apps. The image login can read one image. A room has no identity and no key, and answers only the
office's address, with a password of its own.

**Open to the internet** on the office: port 443, two addresses, a signed token on each request
(`deploy/caddy/Caddyfile`), because rooms have no fixed address to allow; and SSH from `MY_IP`.

**If the office dies** its rooms would run on and cost money. The front door switches off a server
that is silent for 40 minutes, and every five minutes deletes the rooms of a server that is off.

**Spending on Discord.** The front door counts the hours of the office and the containers and
multiplies them by the prices in `cloudflare/front/wrangler.jsonc`: a message each morning, and a
warning at 50, 80 and 100% of the month's dollars, on an expensive day, and when the credit runs
low. It warns; it stops nothing (`HOURS_DAY`, `HOURS_MONTH` and `SPARROW_MAX_ROOMS` do). It takes the
database and the image store as free, and leaves out network traffic, so compare it with the credit in Azure's portal
once a week and put the difference in `CREDIT_USED`. Azure's own budget emails at the same marks,
if Azure allows one on the subscription.

**A new address at home:** run `setup.sh` again with the new `MY_IP`. **Update:** touch
`stay-awake` (§6.6), run `setup.sh` (it sends the new room image), then on the server
`sudo -u sparrow git -C /srv/sparrow pull` and `setup-rooms.sh`, not while a site is building.
**Remove all of it**, sites and database too: `az group delete -n sparrow-rooms` and `-n sparrow`.

---

## 7. Troubleshooting — every error we actually hit

| Symptom | Cause | Fix |
|---|---|---|
| Studio message → `500`, office log `httpx.ConnectError: [Errno 61] Connection refused` in `_handover` | the workshop is not running | start it (§3.6) |
| Workshop won't start: `WORKSHOP_TOKEN must be set (24+ characters)` | no `backend/workshop.env` (the workshop never reads `.env`) | §2: copy the token line into `workshop.env` |
| Workshop won't start: `jails cannot be held to a memory limit` | the user has no systemd of its own | `sudo loginctl enable-linger sparrow`, then start it again |
| Workshop won't start: `WORKSHOP_DEPS=… has no node_modules` | shared site deps not installed | §3.4 |
| Gateway → `503 GATEWAY_SECRET is not set` | missing from `.env` | add it, **restart the office too** |
| Studio / build → `500`, workshop log `FileNotFoundError: … 'bwrap'` | running the workshop on macOS | run the backend in the VM (§4) |
| `setting up uid map: Permission denied` | Ubuntu blocks unprivileged user namespaces | §3.2 sysctl |
| Gateway → `the studio gateway does not support provider 'anthropic'` | studio speaks OpenAI chat-completions only | `SPARROW_PROVIDER=openai` or `azure` |
| Changed `.env`, nothing changed | office reads `.env` only at start | restart the office |
| In the VM, uv starts rebuilding `backend/.venv` | `UV_PROJECT_ENVIRONMENT` not set for that shell | put it in `~/.profile` (§4.2) |
| Material gate: `no such content ask(s): about-2` after a failed answer | facts were already saved by the failed call; `GET /gate` still shows them (known bug) | resend only the `assets` part |
| Material gate: `nav-logo needs one of upload, wordmark` | a logo is never skipped or generated | answer `wordmark` if there is no logo |
| Grey/brown blocks over a person in a photo on the built site | the PII scrub replaced a face region — even a person seen from behind (known issue) | swap the image in the studio, or upload a photo without people |
