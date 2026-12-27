# sparrow API

    sparrow serve --port 8000 --reload      # docs at /docs

Everything the frontend needs. A run takes minutes and stops twice for a human, so it is
not request/response: start a run, stream its progress, answer gates.

## The shape

Every route is a resource under `/v1`, and the HTTP method says what happens to it.

    POST   /v1/suggestions                     autocomplete for the prompt box
    POST   /v1/briefs                          one sentence -> a draft brief (stores nothing)
    POST   /v1/projects                        create from a brief + reference urls -> 201
    GET    /v1/projects?limit=&cursor=         list, newest first, a page at a time
    GET    /v1/projects/{id}                   blackboard, current stage, spend, recent log
    PATCH  /v1/projects/{id}                   share read-only with every signed-in user, or stop
    PATCH  /v1/projects/{id}/brief             correct the brief after gate 1
    POST   /v1/projects/{id}/runs              run until the next gate -> 202 + Location
    GET    /v1/projects/{id}/runs/{rid}        one run (`current` = whatever is running)
    GET    /v1/projects/{id}/runs/{rid}/events its events: replay, then live — SSE
    DELETE /v1/projects/{id}/runs/{rid}        stop it, and any agent turn -> 202
    GET    /v1/projects/{id}/gate              what is being asked, with options
    POST   /v1/projects/{id}/gate/answers      answer it
    POST   /v1/projects/{id}/rebuilds          reset named sections or assets for re-making
    PUT    /v1/projects/{id}/preview           re-bind a drifted export to its path
    GET    /v1/projects/{id}/directions        the design proposals at gate 2
    GET    /v1/projects/{id}/assets            the per-image plan at the material gate
    PUT    /v1/projects/{id}/assets/{aid}      the user's own image or logo (multipart)
    POST   /v1/projects/{id}/images            another of the user's images -> 201
    GET    /v1/projects/{id}/files/{path}      a produced asset, as soon as it exists
    GET    /v1/projects/{id}/specimens/{name}  a rendered design direction
    GET    /v1/projects/{id}/shots/{name}      captures
    GET    /v1/projects/{id}/thumb             the card image
    GET    /v1/projects/{id}/logs[/summary]    the project's log, and what it cost
    POST   /v1/projects/{id}/studio/room       204; the owner is writing a request, open the container
    POST   /v1/projects/{id}/studio/turns      edit the finished site — SSE stream
    GET    /v1/projects/{id}/studio/checkpoints   the edit history
    POST   /v1/projects/{id}/studio/restores   go back to a version (`previous` = undo) -> 201
    GET    /v1/projects/{id}/studio/suggestions | pages
    GET    /v1/projects/{id}/followups         what the fast flow held back to ask
    POST   /v1/projects/{id}/followups         answer it — SSE stream
    GET    /showcase/{name}                    {url} of a site listed in SPARROW_SHOWCASE; no sign-in
    GET    /projects/{id}/preview/*            the built site, served statically (NOT /v1)
    GET    /health                             the only route that needs no token
    POST   /v1/activity                        204; somebody is using the console, so do not sleep

**A built site has an address of its own.** Project details and listing rows carry
`preview_url`: `https://p-<key>.<preview domain>/projects/{id}/preview/`. The key is the
permission — it opens that one project, read-only, for one to two days — so read the URL
afresh rather than storing it. The console's server passes the key to the office as
`X-Sparrow-Preview-Key`; the console's own address never serves a built site. It is null
when `GATEWAY_SECRET` is not set.

**The preview is not versioned, on purpose.** Its path is compiled into every built site
as Next's `basePath`, so moving it would break every export that already exists.

## Errors

Every error, from every route — including a route that does not exist — is an
[RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem document, served as
`application/problem+json`:

```json
{ "type": "about:blank", "title": "Conflict", "status": 409,
  "detail": "this project is advancing — wait for a gate" }
```

**`detail` is always a string**, so a client reads the reason from one place. A request
that does not match the schema (422) also carries the raw validation `errors` beside it.

| status | means |
|---|---|
| 201 | created — `Location` says where (`POST /v1/projects`, images, studio restores) |
| 202 | accepted, happening in the background (a run started, a stop asked for) |
| 400 | the request is understood and refused — `detail` says why, in words to show |
| 401 | no access token, or one that is expired, forged, or for another API — sign in again |
| 403 | signed in, but not allowed: may not build (no `build:sites`, or blocked) for something that spends, or not the owner |
| 404 | no such project, run, or route — **or a project you may not see** (same answer, on purpose) |
| 409 | the project's state forbids it right now (a run in flight, a gate not open) |
| 413 | an upload over 25 MB |
| 422 | the body or query does not match the schema |
| 429 | a limit was reached — `Retry-After` says how many seconds until it frees up (see *Limits*) |
| 503 | the server cannot check tokens: Auth0 is not configured, or unreachable; or the machine is about to sleep and takes no new work |

## Limits

The risk is money, not load: one builder starting $8–13 runs in a loop. Three layers,
every refusal a `429` with `Retry-After` (and `RateLimit-Limit` / `-Remaining` / `-Reset`):

| Layer | Per | Limit |
|---|---|---|
| raw requests, checked **before** the token | client IP | 600 / minute |
| reads (GET) | signed-in user | 240 / minute |
| writes (everything else not below) | signed-in user | 60 / minute |
| runs, studio turns, follow-ups — paid agent work | signed-in user | 10 / hour, shared |
| briefs and studio suggestions — one model call each | signed-in user | 30 / hour |
| containers opened while a request is being written | signed-in user | 20 / day |
| autocomplete suggestions | signed-in user | 240 / hour |
| **runs in flight** | signed-in user | `SPARROW_MAX_PARALLEL_RUNS` (default 1). Attaching to your own run is free |
| **LLM spend** | signed-in user | `SPARROW_DAILY_SPEND_USD` per rolling 24 h (default $15, `0` = off) |
| **LLM spend** | everyone together | `SPARROW_TOTAL_DAILY_SPEND_USD` per rolling 24 h (default $50, `0` = off) |
| **LLM spend** | everyone together | `SPARROW_MONTHLY_SPEND_USD` per calendar month, UTC (off unless set) |
| **generated images / videos** | signed-in user | `SPARROW_DAILY_IMAGES` / `SPARROW_DAILY_VIDEOS` per rolling 24 h (default 40 / 4, `0` = off) |
| **generated images / videos** | everyone together | `SPARROW_TOTAL_DAILY_IMAGES` / `SPARROW_TOTAL_DAILY_VIDEOS` per rolling 24 h (default 150 / 15, `0` = off) |

Accounts listed in `SPARROW_UNCAPPED_USERS` skip the per-user caps, never the totals.

The spending caps are summed from the logs, so they survive a restart. Once one is reached,
a new brief, run, studio turn or follow-up is refused. **Work already started is never
stopped, and a site whose first version is not finished may always continue** — unless that
site has itself cost over $30, which closes the loophole of restarting one build forever. The
total also sets aside $10 for each run in flight. The operator is alerted at 50%, 90% and
100% of the total, and when one run passes $30. Image and video generation are not metered
in dollars, so they are counted instead (`logs/media-usage.jsonl`; a failed generation does
not count). Past an image or video limit a new brief or a new site's run is refused, while
**a site being built still gets its pictures**, up to one person's daily number for that one
site. A studio turn is never refused for it: the agent's `generate_asset` tool says no, and
the agent finishes the change without new imagery and tells the owner. Each run in flight
sets aside 15 images and 2 videos of the total; the operator is alerted at 90% and 100%.

Every one of these answers 429 with a `detail` written for the person: today's AI limit, this
month's, or "busy" when the money left is only set aside for sites being built. The same goes
for the provider's own limit: when the AI account has no credit, a run or edit ends with "The AI
limit is reached", nothing is lost, and new work is refused for 15 minutes before it is tried again.

The client IP comes from the console, which forwards it as `X-Sparrow-Client-IP` (from
Cloudflare's `CF-Connecting-IP`, or the first `X-Forwarded-For` hop). The office believes
that header only from a loopback peer — the console on the same machine. Request counters
are in-process memory: right for one server, and the first thing to move to Redis for more.

## Who may do what

Every route but `/health` needs `Authorization: Bearer <access token>` — an Auth0 access
token issued for this API (`aud` = `AUTH0_AUDIENCE`), RS256-signed by the tenant in
`AUTH0_DOMAIN`. The office checks the signature, audience, issuer and expiry on every
request and keeps no sessions: it is stateless. In practice the browser never sends one —
the console's server adds it (`frontend/src/lib/office.ts`).

| | needs |
|---|---|
| read a project (GET) | its owner, or the project shared with `public_read` |
| anything that spends or changes (every non-GET, and `GET …/studio/suggestions`, which calls a model) | being allowed to build **and** being the project's owner |
| create a project | being allowed to build. The creator becomes its owner (`projects/<id>/access.json`) |
| list projects | returns only the ones you may read; `owned: false` marks a shared one |

Allowed to build: the token carries `build:sites`, or `SPARROW_ANYONE_BUILDS=on` lets in
everyone who is signed in. An account in `SPARROW_BLOCKED_USERS` never is.

A project you may not read answers 404 exactly like one that does not exist, so project ids
cannot be probed. Projects made before sign-in existed belong to `SPARROW_LEGACY_OWNER`, or
to nobody.

```json
PATCH /v1/projects/{id}   { "public_read": true }     -> owner only
```

Sharing is how a demo works: an interviewer signs in with no permissions, sees the shared
projects — the finished site, its gates, its log — and can start nothing.

**Local development:** `SPARROW_AUTH=off` skips all of this — one operator who owns every
project, the way the API worked before sign-in. With neither Auth0 settings nor that flag,
every request is a 503: the server fails closed.

## Stages

    brief → [GATE 1] → sources → design → [GATE 2] → content → [MATERIAL GATE]
          → assets → build → verify → [GATE 3] → done

Four gates. Each is a decision only a human holds; everything between them runs without
asking. CLAUDE.md §8's rule is that gates are few, not that they are three — the count
that matters is "not fifteen", and an approval step that only ever hears yes is what §8
actually rejects.

The material gate (`gate:assets`, kept for compatibility) is the only one that is not a
choice between things the system produced. It is the point at which the user's **real
material** enters the run — both halves of it: their imagery, and the facts about their
business that the copy would otherwise have to invent.

`content` runs before it, drafting every slot on every section, so the handful of
questions the copy raises arrive in the same gate as the image questions rather than
opening a fifth stop.

## The front of the funnel

`POST /v1/suggestions` — completions for a half-typed prompt. An accelerator, never a step: it
returns empty on any failure rather than an error, so a slow or broken completion never
interrupts typing.

**It completes toward what is still unknown about the BUSINESS, not toward a website
shape.** A page shape chosen before the business is understood is a template, and §2 exists
so this system does not hand people templates. Four gaps, each with a bar, worked in order:

| gap | closed once | open | closed |
|---|---|---|---|
| `offering` | you know what it makes and to whom | "a bakery" | "a bakery supplying sourdough to restaurants" |
| `audience` | the buyer is named by role or situation | "restaurants" | "head chefs let down by inconsistent delivery" |
| `specifics` | one concrete checkable fact exists | "high quality" | "the same three loaves for nine years" |
| `purpose` | — only reachable once the first three clear | | |

A closed gap is left alone. Asking which three loaves deepens a gap instead of closing the
next one, and turns an interview into an interrogation.

```json
POST /v1/suggestions   { "q": "a website for my bakery", "limit": 3 }
-> { "gap": "offering",
     "hint": "Say what you make and who buys",
     "suggestions": [
       { "id": "business-customers", "category": "business customers",
         "text": "a website for my bakery that supplies bread and pastries to local cafés" } ] }
```

`gap` and `hint` are for the interface: show what the brief still needs, not only what
could be completed. Each row extends the user's own sentence by one clause, so accepting
one is progress rather than replacement.

`POST /v1/briefs` — the submitted prompt becomes a draft Brief, **without creating the
project**. The draft is returned, not stored (so 200, not 201). The user sees what was
inferred, corrects it, and only then commits with `POST /v1/projects`. CLAUDE.md §2:
nothing is generated until the brief exists and is right.

```json
POST /v1/briefs  { "prompt": "a site for my SOC 2 compliance startup, we sell to fintech
                              engineers who've been through a painful audit. dont use blue,
                              our competitor is blue" }
-> {
  "brief": { "category": "B2B SaaS landing page", "tone": "…", "primary_action": "Book a demo" },
  "constraints": ["dont use blue"],
  "assumed": [
    "I assumed the product is software that helps teams manage SOC 2 compliance rather than
     a consulting-only service.",
    "I assumed booking a demo is the main conversion goal."
  ],
  "confidence": "low"
}
```

`assumed` is phrased so each line is correctable in one sentence — show them as editable
rows, not as a disclosure. `constraints` are the user's own words, extracted verbatim and
never paraphrased.

## When a preview is present but broken

Two things must agree for a preview to render, and they drift independently:
`basePath` in `next.config.ts`, which Next uses for its own `_next/…` URLs, and
the prefix on every `/assets/…` src in the section sources — because
`next/image` with `unoptimized` does **not** prepend `basePath`.

A deploy that serves at the root rewrites both. The result is a page whose
stylesheets load and whose every image 404s, which looks like a broken build
rather than a mismatched one.

Every listing row carries `preview_bound`. `has_preview` says a build EXISTS;
`preview_bound` says it was built for the path the preview serves it from.

```
has_preview  preview_bound   what the UI should do
false        true            no build yet — show the stage, no iframe
true         true            render the iframe
true         false           offer "repair preview", not an iframe
```

```json
PUT /v1/projects/{id}/preview
-> { "project_id": "…", "rebuilt": true, "config_rebound": true,
     "sections_rebound": ["Hero.tsx", "FeatureGrid.tsx"], "preview_bound": true }
```

Idempotent, hence PUT — calling it on a bound project changes nothing and returns
`rebuilt: false`, so the button is safe to leave enabled. It runs `pnpm build`,
so allow up to a couple of minutes.

## Listing projects

```json
GET /v1/projects?limit=50
{ "items": [ { "project_id": "i-want-to-make-a-site-for-my-voice-ai-ag-txgfb",
               "readable": true,
               "product_name": "voiceowl.ai",
               "category": "B2B SaaS landing page",
               "stage": "verify",
               "version": 7,
               "sections": 11,
               "built": 9,
               "assets": 8,
               "has_design_system": true,
               "has_preview": true,
               "updated_at": 1787755412.7 } ],
  "next_cursor": "WzE3ODc3NTU0MTIuNywgImktd2FudC…" }
```

Newest first, by the last change to the blackboard or the site — a dozen projects in directory order buries the
one that was just being worked on.

**Paging.** `limit` is 1–200 (default 50). Pass `next_cursor` back as `cursor` for the
next page; it is `null` on the last one. The cursor is the (updated_at, id) of the last
row seen, not an offset: a project touched while someone pages moves to the top, and an
offset would then skip one row and show another twice. Treat it as opaque — a cursor the
API did not issue is a 400.

**`project_id` is the directory name and it is the only navigable id.** It used to
report the id written INSIDE the blackboard, which a copied project inherits from
its original: `_assetgate-live` listed itself as `crossborder-e2e`, two rows shared
one id, and either one opened the wrong project.

**`has_preview`** says whether there is a built site to show. A project with
`false` has nothing to show yet — don't link its card to the preview.

**`in_studio`** says the first version is finished and is edited in the studio now. Trust
it over `stage`, which stays wherever the pipeline left it (often `verify`). Its card
picture (`/thumb`) is retaken after each change; put `thumb_version` on the picture's URL
so a browser does not keep the old one.

**`readable: false`** means the blackboard predates a schema change. The row still
carries `project_id`, `updated_at` and `has_preview`, because those are read
without parsing it. Show the card, don't crash the list.

## Creating a project

```json
POST /v1/projects                          -> 201, Location: /v1/projects/acme
{
  "project_id": "acme",
  "product_name": "Acme Harness",
  "category": "Developer tool landing page",
  "offering": "An agent harness for codebases…",
  "audience": "Staff engineers at teams of 20-200…",
  "tone": "Precise and technical. No hype about velocity.",
  "primary_action": "Start free",
  "secondary_action": "Read the docs",
  "constraints": ["no purple - every dev tool is purple"],
  "urls": ["https://kiro.dev", "https://cursor.com"]
}
```

`product_name` comes from `POST /v1/briefs` and **must be passed through**. Pass an empty string
if the interviewer could not extract one; **GATE 1 then asks for it** and the run does not
reach a generating stage until it is answered. Do not send a placeholder — the gate is the
only place the name can be settled by the one party who knows it.

Measured across all eight real projects built before that gate existed: `product_name` was
`""` on every single one, and the consequences were visible on every page.

| where | what shipped without the name |
|---|---|
| nav brand mark | `<PhoneCall />` from lucide, `aria-label="Platform home"` |
| `<title>` | `"A platform for businesses to build voice AI agents q"` — the offering, cut mid-word |
| generated hero | a company called **Off-Hook**, invented by the image model and appearing nowhere else |
| generated showcase | **Off-Hook** again, but a different asset in the same run said **voiceowl** |

Two different companies on one page. The name now reaches four places, and each is tested:
the nav wordmark and the footer, the page title and description, `content_editor`'s copy,
and **the curator's asset briefs** — a generated dashboard is told what the product is
called so it renders the user's name instead of guessing one per call.

`tone` is the single strongest lever on how the site looks — see
`experiments/reactbits-01`, where changing that one line moved the design from austere to
kinetic. Worth surfacing prominently in the UI rather than burying it.

## Runs

A run is one leg of the pipeline — from wherever the project is paused to the next gate,
the end, or a failure. It is a resource with its own URL:

```js
const res = await fetch(`/v1/projects/${id}/runs`, { method: "POST" });
// 202 (started) or 200 (one was already in flight — that one, nothing billed twice)
const run = await res.json();
// { id: "run_3f2a…", status: "running", stage: "sources",
//   links: { self: "/v1/projects/{id}/runs/run_3f2a…",
//            events: "/v1/projects/{id}/runs/run_3f2a…/events" } }

const es = new EventSource(run.links.events);
es.onmessage = (e) => {
  const { stage, kind, message, cost, spent } = JSON.parse(e.data);
  // kind: started | progress | blocked | awaiting | done | failed | stopped
};
es.addEventListener("end", () => es.close());
```

**Read the events by the run's id, not by `current`.** A leg can reach its gate in
milliseconds, before the second request arrives. By id, a finished run still replays
its whole history and then ends; `current` would already be nothing. The project's
latest run is kept until the next one starts; older ones are in `GET …/logs`.

The run is driven on a server thread, so closing the stream — or the tab — does not stop
it. To watch a run you did not start (another tab, a reload), read
`GET /v1/projects/{id}/runs/current/events`: everything so far, then the live tail; it
ends at once with `event: end` if nothing is running.

`DELETE /v1/projects/{id}/runs/current` stops it: 202, and the run stops at its next
event with `kind: "stopped"`, so no stage is cut off mid-write and the next run resumes
the same stage. It also cancels a studio agent turn in flight. 409 if nothing is running.

The stream ends when the run hits a gate, finishes, fails or is stopped. On `awaiting`,
call `GET /v1/projects/{id}/gate` for the question and options.

**When every place is taken**, a run or an edit waits. Its stream opens at once and says so
(for an edit, `kind: "status"`, `text: "waiting for a free place, you are next"`), and `DELETE`
on the current run takes it out of the line.

## Gate 2 shows pictures, not prose

The gate that fixes every visual decision downstream was asking things like *"a perforated
remittance-advice ribbon carrying real currency pairs"*. Nobody outside the design agent
can answer that. §8 requires concrete options a business owner can choose between.

Each direction is now **rendered**: its real palette as named swatches, its real typefaces
at real sizes, its buttons in its own colours, its signature in plain words. Alongside
them, a card showing **what the reference sites are actually painted with** — measured
from computed styles, not guessed from a screenshot.

    GET /v1/projects/{id}/specimens/direction-0.png
    GET /v1/projects/{id}/specimens/sources.png

The source card answers the real question behind light-versus-dark: *do you want what your
competitors have, or deliberately not.* Its subtitle counts it — "2 of 3 use a dark
ground" — so a user who wants the opposite can say so.

Every option carries a `specimen` URL. Show the images, not the text.

### "None of these"

The options include one with `choice: "other"`. Answer it with a `note` and the run goes
back to DESIGN and proposes three **new** directions against that instruction:

```json
POST /v1/projects/{id}/gate/answers  { "choice": "other", "note": "darker, not beige" }
```

The note is passed in as a correction to be taken literally, not a nuance to blend. A
`note` is required — without one there is nothing to steer by.

## Gate 2 is a choice, not an approval

The design agent is **deterministic** — three runs on identical inputs produce
byte-identical output (`experiments/variance-01`). So re-rolling a rejected direction
returns the same one, and an approve/reject gate would be inert.

Instead the stage proposes **three directions up front**, each ruling out the last:

```json
GET /v1/projects/{id}/directions
[{ "index": 0, "signature": "The Review Gutter — …",
   "atmosphere": "…", "type": "Recursive / Public Sans",
   "revised": "what the uniqueness pass discarded" }, …]
```

Answer with the index:

```json
POST /v1/projects/{id}/gate/answers   { "choice": 0 }
```

"Which of these" is answerable by a business owner. "Is this good" is not.

## The asset gate

Every AI-built business site dies on stock imagery. CLAUDE.md §2 makes real material the
differentiator, and until this gate existed there was no moment in a run at which a user
could hand the system a file: `curator` read each blueprint's asset briefs and generated
all of them. `Provenance` carried `user_supplied | restyled | generated` from the start
and recorded `generated` every time — which is what a missing gate looks like in the data.

The run stops after the design direction is chosen (so the restyle has a design system to
restyle *to*) and before `assets` runs.

### What the gate asks

```json
GET /v1/projects/{id}/gate
{ "awaiting": true, "gate": "gate:assets",
  "question": "9 image(s) go on this page. For each one: use your own file, have one
               generated from the description, or leave it out?",
  "options": [
    { "asset_id": "product-showcase-1",
      "section_id": "product-showcase",
      "brief": "One product capture showing the unified payments control surface…",
      "prominence": "supporting",
      "uploaded": false,
      "choices": [
        { "choice": "upload",   "label": "Use my own image",
          "detail": "Restyled to the chosen design direction. Any text it gains that the
                     original did not have is rejected.",
          "put_file_to": "/v1/projects/{id}/assets/product-showcase-1" },
        { "choice": "generate", "label": "Generate one from this description" },
        { "choice": "skip",     "label": "No image — build the section from type and layout" }
      ] } ] }
```

`brief` is the blueprint's own words — show it, because it is what a generated image
would be made from and what an uploaded one is expected to show. `prominence` is
`dominant | supporting | thumbnail` and says how large the image lands: a user deciding
whether to go and find a real screenshot needs to know whether it will be the biggest
thing on the page or a 200px tile.

The same list is readable on its own at `GET /v1/projects/{id}/assets`, before the gate and
after it, so the interface never keeps its own copy.

### The other half: invented facts

The copy is drafted by `content_editor` before this gate, and it reports every line where
it had to assert something about the business that the brief does not support — a count, a
price, a customer name, a quotation. Those arrive as options with `"kind": "fact"`:

```json
{ "kind": "fact",
  "ask_id": "testimonial-1",
  "section_id": "testimonial",
  "slot": "quote",
  "question": "Can you provide an approved quote from an engineer who uses the IDE?",
  "draft": "It helps me follow the code before I touch it…",
  "invented": "the engineer quotation",
  "source_example": "",
  "choices": [
    { "choice": "answer", "label": "Give the real answer",
      "detail": "Used verbatim, and never redrafted afterwards.", "field": "text" },
    { "choice": "keep",   "label": "Keep the draft as written" } ] }
```

Image options carry `"kind": "image"` and are otherwise unchanged, so one pass over
`options` splits into two lists under one heading.

**Expect few of these, and sometimes none.** The ide blueprints produce 0 asks for a nav,
0 for a hero and 1 for a testimonial. A section with 39 slots does not produce 39
questions — §11 is right that nobody fills in a 39-field form, so the agent drafts
everything and asks only where it invented a checkable fact. The count varies run to run:
it is a model judgement, not a deterministic check.

Show `draft` as the pre-filled value so the user edits a line rather than facing a blank
box, and `invented` so they can see what they are being asked to confirm.

### Answering

**Per asset, not once for the run.** This is the whole point of the gate: a founder has a
real dashboard screenshot for the hero and nothing at all for the integrations strip. One
global choice forces them to fabricate the second or lose the first.

```json
POST /v1/projects/{id}/gate/answers
{ "assets":  { "product-showcase-1": "upload",
               "feature-grid-1": "generate",
               "logo-wall-1": "skip", "testimonial-1": "skip" },
  "content": { "testimonial-1": "Used by 12 teams at Acme.",
               "hero-1": "" } }
-> { "stage": "assets", "decisions": { … }, "content_answered": 1 }
```

`choice` is ignored at this gate. Every asset in the plan must appear in `assets`; a
partial answer is a `400` naming the ones still undecided. There is deliberately no "do
the same for all of them".

`content` is optional and keyed by `ask_id`. An empty string or an omitted id keeps the
draft — both close the ask, so the gate never asks twice. An answer that is actually typed
replaces the slot and marks it `user_supplied`, which means nothing downstream will
rewrite it. An unknown `ask_id` is a `400` rather than a silent no-op: the user typed a
real fact about their business and must not be left believing it was recorded.

Content answers are applied **before** asset decisions, so a bad asset payload cannot
discard the facts the user just typed.

### Uploading

```
PUT /v1/projects/{id}/assets/{asset_id}
Content-Type: multipart/form-data     file=@dashboard.png
-> { "asset_id": "product-showcase-1", "stored": "product-showcase-1.png",
     "bytes": 1232923,
     "next": "answer the asset gate with this asset set to 'upload'" }
```

PNG, JPEG or WebP, up to 25MB. **Put the file first, then answer the gate.** PUT, because a slot holds one file and a second one replaces it. Answering
`"upload"` for an asset with no file is a `400`, not a quiet fall back to `generate` — a
silent fallback is exactly how every site in this category ends up full of pictures nobody
chose. An upload posted before the gate is answered survives the gate being re-asked, so a
crash between the two does not lose the file.

### What each choice does

| choice | what runs | recorded provenance |
|---|---|---|
| `upload` | the file is **scrubbed of personal and customer data**, then restyled to the chosen design system, and the restyle is checked for text fidelity | `restyled`, or `user_supplied` if the check rejects it |
| `generate` | `curator.generate` from the blueprint's brief — the previous behaviour | `generated` |
| `skip` | nothing; no asset is recorded and the builder composes the section from type and layout | — |

### The PII scrub on uploads

An uploaded dashboard is full of real customer data. The capture this was built against
carries a named user, their work email, a merchant id, five card and transaction ids and
eleven sterling amounts — and before the scrub existed the fidelity gate faithfully
preserved every one of them into the published page.

**It is not a gate.** There are three gates and a fourth would not get finished; more to
the point, there is no version of "yes, publish my customer's email address" worth
stopping the run to ask. It runs automatically and **reports what it changed** on the
event stream:

```
{ "stage": "assets", "kind": "progress",
  "message": "product-showcase-1: real values substituted out of your screenshot before
              anything else saw it — email ×1, identifier ×10, money ×11, org name ×3,
              person name ×1" }
```

The same summary is on the asset as `Asset.scrubbed`. It carries the CATEGORY and the
count and never the value it replaced: that field is read by agents, written into prompts
and copied into logs, which are the paths the scrub exists to keep the value off. The
scrubbed image is written beside the upload as `uploads/{asset_id}--scrubbed.png`, so the
substitution is the user's to check.

Values are **substituted, not blurred** — same length, same currency symbol, same digit
count, same ink, same position. A dashboard screenshot is only worth uploading because it
looks like real software in real use; a scrub that greys out every figure returns
something worse than the leak, because the user stops uploading. Product UI chrome, menu
items, column headers, status words, timestamps, counts, code and repository names are
left alone, and a value that cannot be placed confidently is masked rather than left
readable.

The scrub runs **before the restyle**, not after. `restyle` posts the file to a
third-party image model and what comes back is published at the preview URL; after either,
the data has already left.

A replacement is only ever painted on the row the model pointed at. Nothing overrides
that bound — where the value is not on that row, the scrub masks there instead of hunting
for it elsewhere. There used to be a rescue pass that widened the search past the
neighbouring rows, and it is how a beneficiary's name came to be painted across the
`View all activity ›` link at the foot of a table. Measured over five locate responses
for one capture, **5.1% of placements landed on another row; after the bound, 0 of 112**.
Matching cannot do this job: in-row match errors ran 0.115–0.599 and crossing errors
0.450–0.579, one distribution on top of the other. The cost is masking a little more —
9 masks became 15 over those same responses — which is the right way round.

It reads its own output back and retries once, **masking** whatever still reads rather
than substituting it a second time — the second pass places against the same approximate
box and makes the same mistake, and one masked name beats a published one. Where too much
still reads even so, it **stops substituting and masks every located value instead**, and
the event says so.

Density is what decides how much of a capture survives as substitution rather than mask.
On a dense trade-finance capture — 36 findings, several near-identical account numbers
stacked in one narrow column — the row bound holds (no placement lands on the wrong row)
but a third of the findings cannot be placed on their own row at all, so 24 are
substituted and 12 masked, against 21–23 and 3–5 on the payments dashboard. The masked
version is uglier and it is honest, and the answer is a simpler capture. **A capture that
dense is the known limit of this approach** — not because it comes out wrong any more, but
because it comes out grey.

The read-back is what makes any of this checkable, and it looks for two things: values the
locate pass named that are still legible, matched on shared words rather than exact string
because the two reads of a row disagree (`Foo Food Suppliers Ltd` one pass,
`To Food Suppliers Ltd` the next — on an exact test that row shipped unscrubbed while the
report said otherwise); and money- and email-shaped strings the locate pass **never named
at all**, which nothing was checking before. Both get masked.

**This is a distribution, not a fixed result.** The model returns different boxes and
finds slightly different values on every run, so the honest way to describe the scrub is a
rate over repeated runs, never a single sample. Over five live runs of the same upload:
21–23 values substituted, 3–5 masked, 0 placements on the wrong row, 0 of 24 real values
surviving. Expect the substituted/masked split to move run to run; expect the last two
numbers not to.

### The fidelity gate on uploads

Only the upload path is gated, and the asymmetry is deliberate. A generated image invents
its contents by construction — that is the point, and gating its text would gate the
mechanism. A restyled image is still a picture of the user's **real product**, so any word
the model adds is a claim they never made.

Measured in `experiments/image-probe-02`: asked to clean a capture whose copy was truncated
by a chat widget, the model completed the sentences — "frameworks, adapt", "visibility
across", "grow with you" — plausibly, well, and entirely invented. The output looked
flawless.

So both images are transcribed and compared at word level (a restyle legitimately reflows
text, so line breaks move; a word that was not there before is the defect). A restyle that
invented words is **discarded in favour of the user's own screenshot**, the asset is
recorded as `user_supplied`, and the reason lands in `Asset.rejected` and in a `blocked`
event on the stream. Their real screenshot, unstyled, beats a beautiful one that says
something untrue about their product.

The comparison is **scrubbed-against-restyled**, never upload-against-restyled. The gate
asks whether the image model invented copy, so the ground truth is what the image model
was given. Measured against the upload instead, every substitution the scrub made reads as
a word the restyle invented and every legitimate restyle of a dashboard is rejected. What
falls back on a rejection is the scrubbed image, not the upload — the restyle failing is
no reason to publish the customer data.

There is one restyle attempt and no retry: the failure mode is the model inventing copy,
and a second roll of the same prompt is not evidence it will invent less.

### Nothing to decide

If no blueprint asks for imagery, the gate does not stop the run. A project created before
this gate existed has no plan on disk and generates everything, exactly as it did before.

## Notes for the frontend

- **SSE, not websockets** — one-way progress is all a run needs.
- **Costs are live.** Every event carries its own `cost` and the running `spent`. A full
  run is roughly $1.10; worth showing, since users are spending real money per click.
- **Preview is the real static export**, so it can go straight in an iframe. It is built
  with `basePath` set to `/projects/{id}/preview`, so Next emits that prefix everywhere —
  including inside the RSC payload, which an HTML rewrite on the way out could not reach.
  That is also why the preview is the one route not under `/v1`: the path is baked into
  every export.
- **Old projects may be unreadable.** The schema moved during development; `GET /v1/projects`
  flags those rather than failing.
- **`_RUNS` is in-process.** Restarting the server loses stage position, though nothing on
  the blackboard. Fine for one machine; needs Redis before more than one.
- **Disconnecting does not stop the run.** Deliberate: closing a tab should not throw away
  eight minutes of extraction already paid for. Reconnect with
  `GET /v1/projects/{id}/runs/current/events` for everything so far and the live tail, or
  `GET /v1/projects/{id}` for the current stage, `advancing`, and the log.
- **A second `POST …/runs` while one is in flight returns that run (200), not a new
  one.** Two generators over the same stages would write the same files and bill twice,
  so there is only ever one; a second caller attaches to it.
- **The asset gate answer has a different shape from the others.** Gate 2 takes a
  `choice`; the asset gate takes an `assets` map and rejects a bare `choice`. Worth a
  distinct component rather than reusing the gate widget.
- **A source that will not load is skipped, not fatal.** `extract()` has a 90-second
  wall-clock budget per site; stripe.com intermittently hangs under bot protection rather
  than erroring, and a hung source used to block the whole run silently. The run continues
  with whatever sources did load, and needs at least two.

## Logging and tracing

Everything is written as **JSONL** — one self-describing event per line, appended to a
global `logs/sparrow.jsonl` and a per-project `projects/{id}/logs/run.jsonl`. Per-project
first, because the question is always "what happened on *that* run", and grepping one file
beats filtering a global one.

Four kinds: `http`, `stage`, `llm`, `error`. Correlated by `trace_id` (one per run) and
`span_id` (one per model call), carried in a contextvar so an agent deep in the stack does
not have to be handed them.

    GET /v1/projects/{id}/logs?kind=llm&limit=200  replay
    GET /v1/projects/{id}/logs/summary             what it cost, by agent

### Model calls

The expensive, non-deterministic part, and the part you cannot reconstruct afterwards.
Logged at the provider — the single choke point every call passes through, including ones
curator and the ranking helpers make without going through an Agent:

```json
{"ts": 1787574058.4, "kind": "llm", "message": "interviewer → gpt-5.6-luna",
 "trace_id": "2b2d33bacaae43ad", "project": "acme", "stage": "design",
 "span_id": "5bfad642", "duration_ms": 2674, "cost": 0.0000086,
 "data": {"agent": "interviewer", "provider": "openai", "tier": "cheap",
          "tokens": {"input": 19, "cached": 0, "output": 4, "cache_hit": 0.0},
          "prompt_sha": "32dd1a16b25e", "images": 0}}
```

`prompt_sha` is a hash of the exact system+user text, so two runs that diverged can be
diffed down to the call where they stopped matching — without storing every prompt.

Prompt and response text is stored, capped, only behind `SPARROW_LOG_PROMPTS=1`
(`SPARROW_LOG_PROMPT_CAP`, default 4000 chars). It is bulky and sometimes carries a
client's real material, so it is opt-in.

### Summary

```json
GET /v1/projects/acme/logs/summary
{ "llm_calls": 34, "total_cost": 1.1043, "wall_seconds": 712.4,
  "by_agent": { "builder": {"calls": 6, "cost": 0.8718, "in": 17862, "out": 27532},
                "design_director": {"calls": 3, "cost": 0.3413, …} } }
```

`by_agent` is sorted by spend. On a typical run the builder is ~80% of it.

### Console

The same events print readably to stderr:

    llm   builder          gpt-5.6-sol         3,002 in (90% cached)  5,593 out  $0.1828  47210ms
    http  POST   /v1/projects/acme/runs        202 12ms

`SPARROW_LOG_LEVEL=WARNING` quietens it without affecting what is written to disk.
