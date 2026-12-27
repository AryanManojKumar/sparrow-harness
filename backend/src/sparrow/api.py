"""HTTP surface for the harness.

Thin on purpose. Every endpoint either reads the blackboard or advances the run;
no logic lives here that is not about HTTP.

The shape follows from the three gates. A run is not a request/response — it takes
minutes and stops twice for a human — so the frontend starts a run, streams its
progress, and answers gates. Progress arrives over SSE because that is the
smallest thing that works in a browser without a socket.

Resources, not verbs: every route is a noun under `/v1`, and the HTTP method says
what happens to it. Errors are RFC 9457 problem details everywhere —
`{type, title, status, detail}` — and `detail` is always a string, so a client
has one place to read the reason from.

    POST   /v1/suggestions                    autocomplete a half-typed prompt
    POST   /v1/briefs                         one sentence -> a draft brief (not stored)
    POST   /v1/projects                       create from a brief + reference urls (201)
    GET    /v1/projects?limit=&cursor=        list, newest first, one page at a time
    GET    /v1/projects/{id}                  blackboard + current stage
    PATCH  /v1/projects/{id}/brief            correct the brief after gate 1
    POST   /v1/projects/{id}/runs             run until the next gate (202 + Location)
    GET    /v1/projects/{id}/runs/{rid}       one run: running or finished
    GET    /v1/projects/{id}/runs/{rid}/events  its events: replay, then live (SSE)
    DELETE /v1/projects/{id}/runs/{rid}       stop it (`current` = whatever is running)
    GET    /v1/projects/{id}/gate             what is being asked, and the options
    POST   /v1/projects/{id}/gate/answers     answer it
    POST   /v1/projects/{id}/rebuilds         reset named sections/assets for re-making
    PUT    /v1/projects/{id}/preview          re-bind a drifted export to its path
    GET    /v1/projects/{id}/directions       the design proposals at gate 2
    GET    /v1/projects/{id}/assets           the per-image plan at the asset gate
    PUT    /v1/projects/{id}/assets/{aid}     the user's own image for one slot (multipart)
    POST   /v1/projects/{id}/images           another of the user's images (201)
    GET    /v1/projects/{id}/files|specimens|shots|thumb|logs   artifacts
    POST   /v1/projects/{id}/studio/turns     edit the finished site (SSE stream)
    GET    /v1/projects/{id}/studio/checkpoints   its edit history
    POST   /v1/projects/{id}/studio/restores  go back to a version (`previous` = undo)
    GET    /v1/projects/{id}/studio/suggestions | pages | followups

Not versioned, on purpose:

    GET    /showcase/{name}                    a landing-page site's address (public)
    GET    /projects/{id}/preview/*           the built site. Its path is compiled
                                              into every export as `basePath`, so
                                              moving it would break every built site.
    GET    /health, /docs, /redoc, /openapi.json
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import os
import queue
import shutil
import subprocess
import re
import threading
import time
import uuid
from http import HTTPStatus
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import (APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, Request,
                     UploadFile)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, Response,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from starlette.exceptions import HTTPException as StarletteHTTPException

from sparrow import auth, awake, db, gateway, limits, media, preview_link, rooms, telemetry
from sparrow.blackboard.schema import Blackboard, BuildStatus, Brief, Constraint
from sparrow.orchestrator import Run, Stage
from sparrow import steps
from sparrow import dossier
from sparrow.workshop import store
from sparrow.workshop.client import Workshop, WorkshopError

ROOT = Path(__file__).resolve().parents[3]
SCAFFOLD = ROOT / "scaffold"
PROJECTS = ROOT / "projects"

# The CLI loads this in main(); the API is a second entry point and used to load
# nothing, so SPARROW_PROVIDER was unset here and get_provider() fell through to
# its "openai" default on an Azure-only install. Every route that builds an agent
# then died on a key that is deliberately absent, while the same code under the
# CLI worked. Module level, so it lands before any route imports a provider.
load_dotenv(ROOT / "backend" / ".env")

# Swagger's assets are vendored rather than pulled from jsdelivr. A CDN turns
# "the API docs" into something that depends on the network, an adblocker, and a
# corporate proxy all cooperating — and when it fails it fails as a blank page,
# which reads as "swagger is broken" rather than "a script did not load".
STATIC = Path(__file__).parent / "static"

# The interactive docs describe every route, including the paid ones — a map
# worth not handing to the internet. Off unless asked for, and on by default in
# local development (SPARROW_AUTH=off), where they are the main way to poke it.
DOCS = (os.environ.get("SPARROW_DOCS", "").strip().lower() in {"1", "true", "on"}
        or auth.auth_disabled())


@asynccontextmanager
async def _lifespan(_: FastAPI):
    from sparrow import agent_build, memory, preflight
    agent_build.check_builder()
    memory.start()
    awake.reopen()
    rooms.look_after()
    db.start(_carry_on)
    preflight.report_at_startup()
    yield


app = FastAPI(
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url="/openapi.json" if DOCS else None,
    title="sparrow",
    version="0.1.0",
    description=(
        "Builds a business website from a brief and real reference sites.\n\n"
        "A run is not request/response — it takes ~12 minutes and stops twice for a "
        "human. Start it, stream progress, answer the gates.\n\n"
        "**brief → [GATE 1] → sources → design → [GATE 2] → [ASSET GATE] → assets "
        "→ build → verify → [GATE 3] → done**\n\n"
        "The asset gate is per-image, not per-run: upload your own, generate one, "
        "or skip it. It is the only point at which the user's real material can "
        "enter the run.\n\n"
        "A full run costs roughly $1.10. Every event carries its own cost and the "
        "running total."
    ),
    openapi_tags=[
        {"name": "elicitation", "description":
         "The front of the funnel. Nothing is generated until a brief exists."},
        {"name": "projects", "description": "Create and read."},
        {"name": "run", "description":
         "Drive the pipeline and answer gates. `POST …/runs` starts one and "
         "returns its URL; `GET …/runs/{rid}/events` streams SSE — use curl -N "
         "or EventSource, not the Try-it-out panel, which buffers."},
        {"name": "artifacts", "description": "The built site and its captures."},
    ],
)
# No CORS middleware, deliberately. It used to allow every origin, which let any
# web page a user visited drive this API from their browser. The browser now
# never calls the office at all: it calls the console's own origin, and the
# console's server forwards to the office on 127.0.0.1 with the user's token.
# A cross-origin request therefore has nothing legitimate to do here.

# Requests that spend money although they are GETs: they write suggestions with
# a model call. Everything that is not GET/HEAD spends or changes something.
_SPENDING_GETS = ("/studio/suggestions",)


# The console's server is the office's only legitimate caller, and to the
# office every request it forwards comes from 127.0.0.1 — so per-IP limits
# would put every visitor in one bucket. The console names the real visitor
# in this header (from Cloudflare's CF-Connecting-IP, or X-Forwarded-For).
# It is believed only from a loopback peer: anyone else reaching the office
# directly could write any address they liked into it.
CLIENT_IP_HEADER = "x-sparrow-client-ip"
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if peer in _LOOPBACK:
        forwarded = request.headers.get(CLIENT_IP_HEADER, "").strip()
        if forwarded:
            return forwarded[:64]
    return peer


def _ip_limit(request: Request) -> None:
    """Layer 1 of `limits`, deliberately BEFORE the token is checked: a flood
    of junk tokens should cost a counter, not a signature verification each."""
    limits.check_ip(_client_ip(request))


def _guard(request: Request, user: auth.User = Depends(auth.current_user)) -> auth.User:
    """Every /v1 route and the preview pass through here, once per request.

    1. Who: `auth.current_user` checks the bearer token (401 without one).
    2. May they spend: anything that writes or calls a model needs the
       `build:sites` permission, or SPARROW_ANYONE_BUILDS, and an account that
       is not blocked (403). Anyone else can look at what they may see.
    3. Which project: a project the user may not read answers 404 — the same
       404 as one that does not exist, so ids cannot be probed. One they may
       read but do not own (a shared showcase) can be looked at, not changed.

    The project check lives here rather than in each handler so that a route
    added later is covered without anyone remembering to add it. So does the
    per-user request budget (`limits.check_user`), counted before anything is
    decided so that probing and refused requests use it up too.
    """
    request.state.user = user
    limits.check_user(user.sub, request.method, request.url.path)
    writes = (request.method not in ("GET", "HEAD")
              or request.url.path.endswith(_SPENDING_GETS))
    if writes and auth.is_blocked(user.sub):
        raise HTTPException(403, "this account can no longer build or change sites")
    if writes and not user.can_build:
        raise HTTPException(403, "this account can look but not build — the project "
                                 f"owner has to grant it the {auth.BUILD} permission")
    pid = request.path_params.get("pid")
    if pid is None:
        return user
    d = PROJECTS / pid
    if (not auth.PID.fullmatch(pid) or not (d / "blackboard.json").is_file()
            or not auth.may_read(user, d)):
        raise HTTPException(404, f"no project {pid!r}")
    if writes and not auth.is_owner(user, d):
        raise HTTPException(403, "only the project's owner can change it")
    return user


def _may_preview(request: Request, pid: str) -> None:
    """The preview is opened by the key in its own address (`preview_link`),
    which the console's server passes on. No key: the usual token."""
    key = request.headers.get(preview_link.HEADER)
    if key is None:
        _guard(request, auth.current_user(request))
    elif (not auth.PID.fullmatch(pid) or not preview_link.valid(pid, key)
          or not (PROJECTS / pid / "blackboard.json").is_file()):
        raise HTTPException(404, "this preview link has expired — open it again from Sparrow")


# Every API route hangs off this. `app.include_router(v1)` is the last line of
# the module: FastAPI copies a router's routes when it is included, so a route
# declared after the include would silently not exist.
V1 = "/v1"
# Order matters: FastAPI resolves these in sequence, so the IP check runs
# before `_guard` reaches for the token.
v1 = APIRouter(prefix=V1, dependencies=[Depends(_ip_limit), Depends(_guard)])


def _problem(status: int, detail: str, headers: dict[str, str] | None = None,
             **extra: Any) -> JSONResponse:
    """RFC 9457 problem details. `detail` is always a string: the console turns
    it into the message it shows, in one place, and a list or dict there would
    render as `[object Object]`."""
    try:
        title = HTTPStatus(status).phrase
    except ValueError:
        title = "Error"
    return JSONResponse(
        {"type": "about:blank", "title": title, "status": status,
         "detail": detail, **extra},
        status_code=status, media_type="application/problem+json", headers=headers)


@app.exception_handler(StarletteHTTPException)
async def _http_problem(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # Starlette's own 404 (no such route) and 405 land here too, so a client
    # never has to parse two error shapes.
    return _problem(exc.status_code, str(exc.detail), getattr(exc, "headers", None))


@app.exception_handler(limits.AILimitReached)
async def _on_ai_limit(_: Request, exc: limits.AILimitReached) -> JSONResponse:
    return _problem(429, str(exc), {"Retry-After": str(int(limits.OUT_FOR))})


@app.exception_handler(RequestValidationError)
async def _validation_problem(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = jsonable_encoder(exc.errors())
    detail = "; ".join(f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg', '')}"
                       for e in errors) or "the request does not match the schema"
    return _problem(422, detail, errors=errors)

# Big enough for a 4K dashboard screenshot, small enough that a mistyped upload
# does not fill the disk. The image model resizes to 1536x1024 anyway.
MAX_UPLOAD = 25_000_000

# Live runs, by project id. A halted run keeps its place here so the gate answer
# lands on the same object; losing it costs a re-read of the blackboard, not work.
_RUNS: dict[str, Run] = {}

# A run continues after the client disconnects, deliberately: the work is already
# paid for and a closed tab should not throw away eight minutes of extraction. But
# that makes double-advance reachable — reconnect, press go again, and two
# generators drive the same stages concurrently, writing the same files and
# double-charging. One advance per project at a time.
_ADVANCING: set[str] = set()


# Not CONTENT: in the step-by-step flow it ends at a gate, and the owner may take an hour.
_USES_A_ROOM = {Stage.BRIEF, Stage.SOURCES, Stage.DESIGN, Stage.ASSETS, Stage.BUILD, Stage.VERIFY}


class _Live:
    """One in-flight advance, driven on its own thread, fanned out to any
    number of listeners.

    The run used to be a generator pulled by the HTTP response: Starlette asked
    for the next event only when the client was there to receive it. That made
    two things true that the docstring on /advance claimed were false — closing
    the tab stopped the run mid-stage (one VERIFY died that way, its result
    never recorded), and nobody but the original caller could watch it. A run
    started with curl showed in the console as "Stopped at sources" while the
    server was busy extracting sources.

    Now the generator is consumed here, on a daemon thread, whether or not
    anyone is listening. Every event is appended to `history` and pushed to
    each subscriber's queue; a late subscriber gets the history first and then
    the live tail, so a page opened — or reloaded — mid-run sees the same
    feed as one that started it.
    """

    def __init__(self, pid: str, run: Run, user: str = auth.LOCAL.sub, attempt: int = 1) -> None:
        self.pid = pid
        self.attempt = attempt  # 2: carried on after the office was restarted
        self.outcome = ("done", "")
        self.user = user        # who started it, for the parallel-run limit
        self.spent_at_start = _real_spend(pid)["total"]
        self.media_at_start = media.used(0.0, {pid})
        self._costly_flagged = False
        # A run is a resource with its own URL. The id is what lets a client
        # start a run and then read ITS events, rather than "whatever is
        # running now" — which, for a leg that reaches its gate in
        # milliseconds, is already nothing by the time the GET arrives.
        self.id = "run_" + uuid.uuid4().hex[:12]
        self.started_at = time.time()
        self.history: list[dict[str, Any]] = []
        self.subs: list[queue.Queue] = []
        self.done = False
        self.lock = threading.Lock()
        self.run = run
        # When the run last reported anything. A stage that hangs reports
        # nothing; measured once as thirty hours of silence with `advancing:
        # true`, and nothing anywhere said it had stopped moving.
        self.last_event_at = time.monotonic()
        self.thread = threading.Thread(target=self._drive, args=(run,),
                                       name=f"advance:{pid}", daemon=True)

    def start(self) -> "_Live":
        _ADVANCING.add(self.pid)
        _LIVE[self.pid] = self
        _LATEST[self.pid] = self
        limits.mark_work(PROJECTS / self.pid, "run")
        self.thread.start()
        threading.Thread(target=self._watch, name=f"watch:{self.pid}",
                         daemon=True).start()
        return self

    def _watch(self) -> None:
        """Release a run that has stopped reporting.

        A thread cannot be killed, and a stage blocked inside a call that never
        returns holds the project forever: measured once as thirty hours at
        `advancing: true`, every later /advance attaching to the dead run. Past
        the limit the run is asked to stop at its next event, its listeners are
        told, and the project is released so the next /advance starts afresh
        from the persisted stage. The limit is longer than any single model,
        image or video call is allowed to take.
        """
        limit = float(os.environ.get("SPARROW_STALL_SECONDS", "1500"))
        while not self.done:
            time.sleep(min(30.0, limit / 4))
            if self.done:
                return
            silent = time.monotonic() - self.last_event_at
            if silent < limit:
                continue
            self.run.stop_requested = True
            self._publish({"stage": self.run.stage.value, "kind": "failed",
                           "message": f"no progress for {silent / 60:.0f} min — the run "
                                      "was released; advance again to retry this stage",
                           "cost": 0, "data": {}, "spent": _real_spend(self.pid)["total"]})
            self._finish()
            return

    def _finish(self) -> None:
        with self.lock:
            if self.done:
                return
            self.done = True
            for q in self.subs:
                q.put(None)
        awake.BUILDS.leave(self, *self.outcome)
        db.project(PROJECTS / self.pid)
        # Only if this is still the project's live run: a released, stalled
        # run that wakes later must not evict the fresh one that replaced it.
        if _LIVE.get(self.pid) is self:
            limits.mark_work(PROJECTS / self.pid, "idle")
            rooms.release(self.pid)
            _LIVE.pop(self.pid, None)
            _ADVANCING.discard(self.pid)

    def spent(self) -> float:
        return max(0.0, _real_spend(self.pid)["total"] - self.spent_at_start)

    def _check_cost(self) -> None:
        """Tell the operator about a build costing far more than one should.
        It is never stopped for it: they can decide to (DELETE …/runs)."""
        if self._costly_flagged or self.spent() < limits.COSTLY:
            return
        self._costly_flagged = True
        from sparrow import alerts
        alerts.notify(f"costly:{self.id}", f"One build has passed ${limits.COSTLY:.0f}",
                      f"{self.pid} has cost ${self.spent():.2f} in this run and is still "
                      "going. It will not be stopped automatically.")

    def _drive(self, run: Run) -> None:
        def waiting(ahead: int) -> None:
            self._publish({"stage": run.stage.value, "kind": "progress",
                           "message": "waiting for a free place to build — "
                                      + (f"{ahead} ahead of you" if ahead else "you are next"),
                           "cost": 0, "data": {}, "spent": self.spent_at_start})

        try:
            if not awake.BUILDS.enter(self, waiting, lambda: run.stop_requested,
                                      (self.pid, self.user, "build", self.attempt)):
                run.stop_requested = False      # it was about this run, not the next
                return
            rooms.hold(self.pid)
            stage = None
            if run.pending is None and run.stage in _USES_A_ROOM:
                rooms.ready(self.pid)       # opens while the first stage thinks
            for ev in run.advance():
                if run.stage is not stage:
                    stage = run.stage
                    db.project(PROJECTS / self.pid)
                self._publish({"stage": ev.stage.value, "kind": ev.kind,
                               "message": ev.message, "cost": ev.cost,
                               "data": ev.data, "spent": _real_spend(self.pid)["total"]})
                self._check_cost()
        except Exception as e:  # advance() catches stage errors; this is the rest
            self._publish({"stage": run.stage.value, "kind": "failed",
                           "message": f"{type(e).__name__}: {e}", "cost": 0,
                           "data": {}, "spent": _real_spend(self.pid)["total"]})
        finally:
            if _first_version_ready(run):
                if _mark_site(self.pid, "finished_at"):
                    _tell_build(self.pid, "finished")
            elif self.outcome[0] == "stopped":
                _tell_build(self.pid, "stopped")
            self._finish()

    def _publish(self, payload: dict[str, Any]) -> None:
        with self.lock:
            if payload["kind"] in ("failed", "stopped"):
                self.outcome = (payload["kind"], str(payload["message"]))
            self.last_event_at = time.monotonic()
            self.history.append(payload)
            for q in self.subs:
                q.put(payload)

    def subscribe(self) -> tuple[list[dict[str, Any]], queue.Queue | None]:
        """A snapshot of everything so far, plus a queue for what follows —
        or None for the queue if the run already finished."""
        with self.lock:
            if self.done:
                return list(self.history), None
            q: queue.Queue = queue.Queue()
            self.subs.append(q)
            return list(self.history), q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)


_LIVE: dict[str, _Live] = {}

# The most recent run per project, finished or not. `_LIVE` forgets a run the
# moment it ends; this keeps its history until the next run replaces it, so
# `GET …/runs/{rid}/events` can replay a leg that finished before the client
# subscribed. One per project: a run's history is a few hundred small events,
# and older ones are in the project's log (`GET …/logs`).
_LATEST: dict[str, _Live] = {}


def _run_view(live: _Live) -> dict[str, Any]:
    base = f"{V1}/projects/{live.pid}/runs/{live.id}"
    return {"id": live.id, "project_id": live.pid,
            "status": "finished" if live.done else "running",
            "started_at": live.started_at, "events": len(live.history),
            "stage": live.run.stage.value,
            "links": {"self": base, "events": f"{base}/events"}}


def _boards(user: auth.User, shared: bool = False) -> list[Path]:
    """The blackboards to look at for this person: their own, and with `shared`
    those anybody may see. Only where to look; the caller still checks each one."""
    known = None if user is auth.LOCAL else db.project_ids(user.sub, shared)
    if known is None:
        return list(PROJECTS.glob("*/blackboard.json"))
    return [f for pid in known if (f := PROJECTS / pid / "blackboard.json").is_file()]


def _owned_dirs(user: auth.User) -> list[Path]:
    return [f.parent for f in _boards(user)
            if auth.PID.fullmatch(f.parent.name) and auth.is_owner(user, f.parent)]


_SPEND_CACHE: dict[str, tuple[tuple, dict[str, float]]] = {}


def _real_spend(pid: str) -> dict[str, float]:
    """What a project has really cost: the pipeline's calls from its run log,
    plus every agent call from the gateway's usage log.

    The console used to show `run.spent`, which carries a summary of the agent
    calls made during a build and nothing of studio turns: one real site showed
    $24 against the $33 actually billed, and every dollar missing was the
    agent's. Cached on both files' size and mtime, because the live run asks
    after every event.
    """
    d = PROJECTS / pid
    files = (d / "logs" / "run.jsonl", gateway.USAGE_LOG)
    key = tuple((f.stat().st_size, f.stat().st_mtime_ns) if f.is_file() else None
                for f in files)
    hit = _SPEND_CACHE.get(pid)
    if hit is not None and hit[0] == key:
        return hit[1]
    pipeline = limits.spent_since([d], 0.0)
    agent = limits.gateway_spent_since(gateway.USAGE_LOG, {pid}, 0.0)
    out = {"total": round(pipeline + agent, 4), "pipeline": round(pipeline, 4),
           "agent": round(agent, 4)}
    _SPEND_CACHE[pid] = (key, out)
    return out


# Checking the caps and registering the run they allowed must be one step, or
# two people starting together both fit under what was left for one.
_MONEY = threading.Lock()


def _check_open() -> None:
    """Nothing new starts once the machine is about to be switched off."""
    limits.check_provider()
    if awake.closing():
        raise HTTPException(503, "Sparrow is about to go to sleep, so nothing new can start. "
                                 "Your work is saved. Reload the page in a few minutes.",
                            headers={"Retry-After": "180"})


def _check_money(user: auth.User) -> None:
    """Refuse NEW paid work past the user's daily cap or everyone's (429).

    Only ever called before something starts. Nothing in flight is stopped,
    and one half-built site a day is let through to finish — see `_may_finish`.
    """
    since = time.time() - limits.DAY
    # Pipeline calls are in the run logs; the studio agent's are only in the
    # gateway's usage log. Both, or the cap misses most of an agent's spend.
    if limits.daily_cap() and not limits.is_uncapped(user.sub):
        dirs = _owned_dirs(user)
        limits.check_spend(
            limits.spent_since(dirs, since)
            + limits.spent_since([PROJECTS / "_api"], since, spender=user.sub)
            + limits.gateway_spent_since(gateway.USAGE_LOG, {d.name for d in dirs}, since))
    begin, _ = limits.month()
    for cap, since, period, check in (
            (limits.monthly_cap(), begin, "month", limits.check_month),
            (limits.total_daily_cap(), since, "day", limits.check_total)):
        if not cap:
            continue
        spent = (limits.spent_since([f.parent.parent for f in PROJECTS.glob("*/logs/run.jsonl")],
                                    since)
                 + limits.gateway_spent_since(gateway.USAGE_LOG, None, since))
        reserved = sum(max(0.0, limits.RESERVE - live.spent())
                       for live in list(_LIVE.values()) if not live.done)
        reserved += sum(max(0.0, limits.EDIT_RESERVE - e.spent())
                        for e in list(_EDITS.values()))
        _spend_alert(spent, reserved, cap, period)
        check(spent, reserved)


# Whether each user is past a cap, for the calls too small and too frequent to
# read every log for: suggestions arrive as fast as someone types.
_PAST_CAP: dict[str, tuple[float, bool]] = {}


def _past_cap(user: auth.User) -> bool:
    at, past = _PAST_CAP.get(user.sub, (0.0, False))
    if time.time() - at > 60:
        try:
            _check_money(user)
            past = False
        except HTTPException:
            past = True
        _PAST_CAP[user.sub] = (time.time(), past)
    return past


def _check_media(user: auth.User) -> None:
    """Refuse a NEW site past the daily number of generated images or videos
    (429): it would be built with holes where its pictures go. Studio edits are
    not refused here — most need no new imagery, and the agent's tool says no
    to the ones that do (`media.claim`)."""
    since = time.time() - limits.DAY
    if not limits.is_uncapped(user.sub):
        kind = media.over(media.used(since, {d.name for d in _owned_dirs(user)}),
                          media.user_limit)
        if kind:
            limits.refuse_media(kind, media.user_limit(kind))
    reserved = dict.fromkeys(media.KINDS, 0)
    for live in list(_LIVE.values()):
        if not live.done and limits.first_version_underway(PROJECTS / live.pid):
            made = media.used(0.0, {live.pid})
            for k in media.KINDS:
                reserved[k] += max(0, media.RESERVE[k] - (made[k] - live.media_at_start[k]))
    used = media.used(since)
    if media.over(used, media.total_limit):
        limits.refuse_total()
    if media.over(used, media.total_limit, reserved):
        limits.refuse_busy()


def _spend_alert(spent: float, reserved: float, cap: float, period: str = "day") -> None:
    """Warn at half and nine-tenths of a total cap, and when it is reached and
    people are being turned away: once a day each, or once a month. About the total only — one
    person using their own allowance is normal, not news."""
    from sparrow import alerts

    monthly = period == "month"
    today = time.strftime("%Y-%m" if monthly else "%Y-%m-%d", time.gmtime())
    name = "monthly" if monthly else "daily"
    detail = (f"${spent:.2f} of ${cap:.2f} {'this month' if monthly else 'in the last 24 hours'}, "
              f"everyone together, plus ${reserved:.2f} set aside for builds in progress. Images and video not included.")
    if spent + reserved >= cap:
        alerts.notify(f"spend:total:full:{today}",
                      f"{name.capitalize()} spending cap reached: new sites and edits are being refused", detail)
        return
    for share in (0.9, 0.5):
        if spent >= share * cap:
            alerts.notify(f"spend:total:{share}:{today}",
                          f"Spend at {round(share * 100)}% of the {name} cap", detail)
            return


# ── a site that has started always finishes ─────────────────────────────────
# One site is several runs: it can pause at a gate, be stopped, or lose its
# server, and each time a new POST …/runs carries on. So "started" is a fact
# about the site, on disk, not about the run.

def _site_marks(pid: str) -> dict[str, float]:
    return limits.site_marks(PROJECTS / pid)


def _mark_site(pid: str, what: str, again: bool = False) -> bool:
    """True when this is the first time."""
    marks = _site_marks(pid)
    if what in marks and not again:
        return False
    try:
        (PROJECTS / pid / limits.MARKS_FILE).write_text(
            json.dumps({**marks, what: time.time()}), encoding="utf-8")
    except OSError:
        return False    # worst case the caps apply to it again; the run itself is unaffected
    return what not in marks


def _tell_build(pid: str, what: str) -> None:
    """Every site, on Discord: when it is started, when its first version is
    ready, when its owner stops it. (A failure is an alert of its own, from
    `telemetry`.) Never in the way of the build."""
    from sparrow import alerts
    try:
        midnight = time.time() - (time.time() + 19800) % 86400      # in India
        marks = [limits.site_marks(f.parent) for f in PROJECTS.glob(f"*/{limits.MARKS_FILE}")]
        mark = "finished_at" if what == "finished" else "started_at"
        times = [m[mark] for m in marks if isinstance(m.get(mark), (int, float))]
        lines = []
        if what != "started":
            began = _site_marks(pid).get("started_at")
            if began:
                lines.append(f"{(time.time() - began) / 60:.0f} min after it was started, "
                             "its owner's answers included")
            made = media.used(0.0, {pid})
            lines.append(f"${_real_spend(pid)['total']:.2f} of AI, {made['image']} image(s), "
                         f"{made['video']} video(s)")
        if what != "stopped":
            lines.append(f"{what} today: {sum(t >= midnight for t in times)}, in all: {len(times)}")
        now = sum(not l.done and l.pid != pid for l in list(_LIVE.values())) + (what == "started")
        lines.append(f"being built now: {now}")
        icon = {"started": "🏗️", "finished": "✅", "stopped": "⏹️"}[what]
        alerts.deliver(alerts.format_alert(f"Build {what}: {pid}", "\n".join(lines), icon=icon))
    except Exception as e:  # noqa: BLE001 — a message is not worth a build
        print(f"build message: {type(e).__name__}: {e}", flush=True)


def _first_version_ready(run: Run) -> bool:
    # VERIFY raises the preview gate while the pointer still says VERIFY.
    return (run.stage in (Stage.GATE_PREVIEW, Stage.DONE)
            or (run.pending is not None and run.pending.gate is Stage.GATE_PREVIEW))


def _underway(pid: str) -> bool:
    """Its first version was let start and is not finished: no cap applies,
    unless it has already cost far more than a site should (`limits.COSTLY`)."""
    return (limits.first_version_underway(PROJECTS / pid)
            and _real_spend(pid)["total"] < limits.COSTLY)


def _may_finish(user: auth.User, pid: str) -> bool:
    """Whether a refused start goes ahead anyway: the site is half built, and it
    is the one site its owner may finish past the caps today.

    It was every half-built site. Starting ten, stopping them and finishing them
    later spent up to `COSTLY` on each, with both caps already reached.
    """
    if not _underway(pid):
        return False
    since = time.time() - limits.DAY
    passed = {d.name for d in _owned_dirs(user)
              if limits.site_marks(d).get(limits.OVER_LIMIT, 0) >= since}
    if passed - {pid}:
        return False
    if pid not in passed:
        _mark_site(pid, limits.OVER_LIMIT, again=True)
    return True


def _find_run(pid: str, rid: str) -> _Live | None:
    """`current` is whatever is running now; an id is that run, running or
    finished, while it is still the project's latest."""
    if rid == "current":
        return _LIVE.get(pid)
    latest = _LATEST.get(pid)
    return latest if latest is not None and latest.id == rid else None


def _sse_response(body) -> StreamingResponse:
    return StreamingResponse(body, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


async def _tail(q: queue.Queue):
    """What arrives in `q` until None, as events. Never waits on a thread: the
    office has 40 for every request there is, and one listener each held them
    all, so the fortieth open tab stopped the whole console."""
    quiet = 0.0
    while True:
        try:
            payload = q.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.2)
            quiet += 0.2
            if quiet >= 15:         # and a listener that went away is noticed here
                quiet = 0.0
                yield ": keepalive\n\n"
            continue
        if payload is None:
            return
        quiet = 0.0
        yield f"data: {json.dumps(payload)}\n\n"


async def _sse(live: _Live):
    """Replay, then tail."""
    history, q = live.subscribe()
    try:
        for payload in history:
            yield f"data: {json.dumps(payload)}\n\n"
        if q is None:
            yield "event: end\ndata: {}\n\n"
            return
        async for piece in _tail(q):
            yield piece
        yield "event: end\ndata: {}\n\n"
    finally:
        if q is not None:
            live.unsubscribe(q)


class SuggestRequest(BaseModel):
    q: str
    limit: int = 5

    model_config = {"json_schema_extra": {"examples": [
        {"q": "a website for my compliance", "limit": 5}]}}


class InterviewRequest(BaseModel):
    prompt: str

    model_config = {"json_schema_extra": {"examples": [{"prompt":
        "a site for my SOC 2 compliance startup, we sell to fintech engineers "
        "who have been through a painful audit. dont use blue, our competitor is blue"}]}}


class CreateProject(BaseModel):
    # Becomes a directory name, so it is held to the same rule as every other
    # project id. Unchecked, `../anything` created directories outside
    # `projects/` — the console's slugify never sends one, but the API is the
    # authority, not the client.
    project_id: str = Field(pattern=auth.PID.pattern)
    # Carried from /interview. Without it every builder invents its own name and
    # the page ships with a different product in the nav than in the footer —
    # observed as LedgerRoute vs Railform on one page. The Brief field existed;
    # this request model did not have it, so it was extracted and then dropped
    # on the floor between the two calls.
    product_name: str = ""
    category: str
    offering: str
    audience: str
    tone: str
    primary_action: str
    secondary_action: str | None = None
    constraints: list[str] = []
    urls: list[str] = []
    # One of `urls`, when the owner already knows which site the page should
    # follow. Otherwise the pipeline picks one from the brief.
    main_reference: str | None = None
    # "fast": build the first version straight away — one direction, adopted
    # without asking, every question about the owner's material asked after
    # the page exists. "gated": three directions and the material gate first.
    flow: Literal["fast", "gated"] = "fast"

    model_config = {"json_schema_extra": {"examples": [{
        "project_id": "acme",
        "product_name": "Acme Harness",
        "category": "Developer tool landing page",
        "offering": "An agent harness for codebases. Runs a fleet of coding agents "
                    "under a shared plan, every change reviewable as a diff.",
        "audience": "Staff engineers at teams of 20-200 who found a coding agent "
                    "unreviewable at scale.",
        "tone": "Precise and technical. No hype about velocity. THE STRONGEST FIELD "
                "HERE — it moves the design more than anything else.",
        "primary_action": "Start free",
        "secondary_action": "Read the docs",
        "constraints": ["no purple - every dev tool is purple"],
        "urls": ["https://kiro.dev", "https://cursor.com"]}]}}


class GateAnswer(BaseModel):
    """At gate 2 `choice` is a direction index; elsewhere it is approve/revise.

    At the ASSET gate neither is used: `assets` carries one decision per image.
    A single `choice` cannot express the answer, and that is the whole point of
    the gate — a founder has a real dashboard screenshot for the hero and
    nothing at all for the integrations strip. One global choice would force
    them to fabricate the second or lose the first.
    """

    choice: str | int | None = None
    note: str | None = None
    # At GATE 1, when the interviewer could not extract a name from the prompt.
    # It is the only field that gate takes, and it is required there: measured
    # across eight real projects, `product_name` was "" on every one and the
    # sites shipped anonymous while their generated screenshots invented brands
    # of their own.
    product_name: str | None = None
    assets: dict[str, str] | None = None    # asset_id -> upload | generate | skip
                                            # nav-logo -> upload | wordmark
    content: dict[str, str] | None = None   # ask_id -> the user's real answer
                                            # (omit or empty to keep the draft)

    model_config = {"json_schema_extra": {"examples": [
        {"product_name": "Acme Harness"},
        {"choice": 0, "note": "the ledger direction"},
        {"assets": {"nav-logo": "upload", "hero-1": "upload",
                    "feature-grid-1": "generate", "feature-grid-2": "skip"}},
        {"choice": "approve"}]}}


def _run_for(pid: str) -> Run:
    if pid in _RUNS:
        return _RUNS[pid]
    if not (PROJECTS / pid / "blackboard.json").exists():
        raise HTTPException(404, f"no project {pid!r}")
    urls = json.loads((PROJECTS / pid / "urls.json").read_text()) \
        if (PROJECTS / pid / "urls.json").exists() else []
    from sparrow import agent_build
    agent = agent_build.enabled()
    run = Run(pid, ROOT, {
        Stage.BRIEF: steps.step_brief,
        Stage.SOURCES: lambda r: steps.step_sources(r, urls),
        Stage.DESIGN: steps.step_design,
        # CONTENT was missing from this map while the CLI had it, so every run
        # driven through the API skipped the copy stage entirely: no drafted
        # slots, no provenance, and `content_asks` empty at the material gate,
        # which made half of that gate silently unreachable. A stage absent from
        # this dict is not an error — `_advance` treats it as a gate with
        # nothing pending and steps over it.
        Stage.CONTENT: steps.step_content,
        Stage.GATE_ASSETS: steps.step_asset_gate,
        Stage.ASSETS: agent_build.step_assets if agent else steps.step_assets,
        # The agent designs the site (experiment dsh-builder-02, B+): no
        # composer, and BUILD/VERIFY run in the workshop. VERIFY follows how
        # the site was actually built, not the current setting, so a project
        # built either way finishes the way it started.
        Stage.BUILD: agent_build.step_build if agent else steps.step_build,
        Stage.VERIFY: lambda r: (agent_build.step_verify(r)
                                 if agent_build.agent_designed(r.dir) else steps.step_verify(r)),
        **({} if agent else {Stage.COMPOSE: steps.step_compose}),
    })
    # Resume where the project actually got to. Without this a server restart
    # sends every project back to `brief`, and the next /advance re-extracts
    # every reference site — a whole run's cost, spent silently, for nothing.
    try:
        bb = Blackboard.model_validate_json(
            (PROJECTS / pid / "blackboard.json").read_text())
        run.stage = Stage(bb.stage)
        if run.stage is Stage.BRIEF:
            run.stage = _infer_stage(PROJECTS / pid, bb)
    except (ValueError, KeyError):
        pass          # an unknown stage string: start from the top, as before
    run.restore_pending()
    run.restore_spent()
    _RUNS[pid] = run
    return run


def _infer_stage(d: Path, bb: Blackboard) -> Stage:
    """Where a project got to, for one written before the stage was recorded.

    `Blackboard.stage` defaults to "brief", and every project built before it
    existed carries that default — nine finished sites all reporting they had
    not started. Clicking one made the next /advance re-extract every reference
    site and re-run the whole pipeline: a full run's cost, for a project that
    was already built.

    Read from artifacts on disk rather than trusting the default, and only ever
    when the recorded stage IS the default — a project genuinely sitting at
    brief has none of these.
    """
    if (d / "workspace/out/index.html").is_file():
        # It has a built, exported site. Whatever else is true, the pipeline is
        # past the point where re-running it is free.
        return Stage.GATE_PREVIEW
    if bb.sections and bb.design_system is not None:
        return Stage.BUILD
    if bb.design_system is not None:
        return Stage.GATE_DESIGN
    if (d / "blueprints").is_dir() and any((d / "blueprints").iterdir()):
        return Stage.DESIGN
    # Only past BRIEF if the brief is COMPLETE. "Has a brief" was the test, and
    # a project created a second ago through POST /projects has one — so this
    # returned SOURCES for every new project and the name gate in `step_brief`
    # never ran through the API. Measured: a site whose nav read "The platform"
    # because `product_name` was "" and nothing had asked. The CLI, which does
    # not infer, asked every time.
    if bb.brief is not None and bb.brief.product_name.strip():
        return Stage.SOURCES
    return Stage.BRIEF


@app.middleware("http")
async def log_requests(request, call_next):
    """Every request, with its duration and the trace it belongs to.

    The project id is pulled out of the path so an HTTP line lands in the same
    per-project log as the model calls it caused — otherwise you have two
    records of one run and no way to line them up.
    """
    import time as _t

    parts = request.url.path.strip("/").split("/")
    if parts and parts[0] == V1.strip("/"):
        parts = parts[1:]           # /v1/projects/{id}/… and /projects/{id}/preview alike
    project = parts[1] if len(parts) > 1 and parts[0] == "projects" else None
    # The id names the log FILE (`projects/<id>/logs/run.jsonl`), and this runs
    # before any sign-in check. Unchecked, `/v1/projects/../x` appended to
    # `logs/run.jsonl` outside `projects/`, and any made-up id created a
    # directory for itself — for anyone, signed in or not. Only an id that is
    # a plain name AND an existing project gets its own log; the rest go to
    # the shared one.
    if project is not None and not (auth.PID.fullmatch(project)
                                    and (PROJECTS / project / "blackboard.json").is_file()):
        project = None
    t0 = _t.perf_counter()
    with telemetry.trace(project or "_api"):
        try:
            response = await call_next(request)
        except Exception as e:
            telemetry.log_error(f"{request.method} {request.url.path}", e)
            raise
        # Who made the request, set by `_guard` once the token checked out —
        # so a stolen session shows up in the log as requests under one user
        # id that the owner does not recognise, and can be revoked.
        user = getattr(request.state, "user", None)
        if (user is not None and request.method not in ("GET", "HEAD")
                and not request.url.path.endswith("/client-errors")):
            awake.touch()
        telemetry.log_http(
            request.method, request.url.path, response.status_code,
            int((_t.perf_counter() - t0) * 1000),
            query=str(request.url.query) or None,
            user=user.sub if user is not None else None,
        )
        return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/docs", include_in_schema=False)
def swagger() -> Any:
    if not DOCS:
        raise HTTPException(404, "Not Found")
    return get_swagger_ui_html(
        openapi_url="/openapi.json", title="sparrow — API",
        swagger_js_url="/static/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger-ui.css",
        swagger_favicon_url="/static/favicon.svg",
    )


@app.get("/redoc", include_in_schema=False)
def redoc() -> Any:
    if not DOCS:
        raise HTTPException(404, "Not Found")
    return get_redoc_html(
        openapi_url="/openapi.json", title="sparrow — API",
        redoc_js_url="/static/redoc.standalone.js",
        redoc_favicon_url="/static/favicon.svg",
    )


@v1.post("/suggestions", tags=["elicitation"], summary="Autocomplete a half-typed prompt")
def suggest(body: SuggestRequest, user: auth.User = Depends(_guard)) -> dict[str, Any]:
    """Autocomplete for the prompt box.

    Completions aim at what is still UNKNOWN about the business, not at a website
    shape. A page shape chosen before the business is understood is a template, and
    the point of §2 is that this system does not hand people templates. `gap` says
    which of offering / audience / specifics / purpose it aimed at, so the interface
    can show what the brief still needs.

    An accelerator, never a step: it returns empty rather than an error on anything
    going wrong, because a failed completion must not interrupt typing.
    """
    from sparrow.agents.interviewer import Interviewer

    if _past_cap(user):
        return {"gap": None, "hint": "", "suggestions": []}
    with telemetry.spending(user.sub):
        return Interviewer().suggest(body.q, body.limit)


@v1.post("/briefs", tags=["elicitation"],
         summary="Turn one sentence into a draft brief (stores nothing)")
def interview(body: InterviewRequest, user: auth.User = Depends(_guard)) -> dict[str, Any]:
    """One sentence in, a structured brief out — plus what had to be assumed.

    Deliberately does NOT create the project, and stores nothing: the draft is
    returned, not kept, so this answers 200 rather than 201. The user sees the
    brief, corrects the assumptions, and only then commits with POST
    /v1/projects: CLAUDE.md §2, nothing is generated until the brief exists and
    is right.

    The first step of a new site, so the spending caps are checked here too:
    better refused now than after correcting a brief that cannot be built.
    """
    limits.check_provider()
    _check_money(user)
    _check_media(user)
    from sparrow.agents.interviewer import BriefDraft

    with telemetry.spending(user.sub):
        brief, constraints, assumed, confidence = BriefDraft().interview(body.prompt)
    return {
        "brief": brief.model_dump(mode="json"),
        "constraints": [c.text for c in constraints],
        "assumed": assumed,
        "confidence": confidence,
    }


@v1.post("/projects", tags=["projects"], status_code=201,
         summary="Create a project from a brief and reference urls")
def create_project(body: CreateProject, response: Response,
                   user: auth.User = Depends(_guard)) -> dict[str, Any]:
    d = PROJECTS / body.project_id
    if (d / "blackboard.json").exists():
        raise HTTPException(409, "project already exists")
    d.mkdir(parents=True, exist_ok=True)
    # Ownership first: a crash after this leaves a project its creator can
    # see and clean up, never one that belongs to nobody.
    auth.write_access(d, user.sub)
    bb = Blackboard(
        project_id=body.project_id,
        brief=Brief(product_name=body.product_name.strip(),
                    category=body.category, offering=body.offering,
                    audience=body.audience, tone=body.tone,
                    primary_action=body.primary_action,
                    secondary_action=body.secondary_action),
        constraints=[Constraint(id=f"c{i+1}", text=t)
                     for i, t in enumerate(body.constraints)],
    )
    (d / "blackboard.json").write_text(bb.model_dump_json(indent=2))
    (d / "urls.json").write_text(json.dumps(body.urls))
    if body.main_reference:
        (d / steps.MAIN_REFERENCE).write_text(body.main_reference.strip())
    (d / steps.FLOW).write_text(body.flow)
    steps.make_workspace(_run_for(body.project_id), SCAFFOLD)
    db.project(d)
    response.headers["Location"] = f"{V1}/projects/{body.project_id}"
    return {"project_id": body.project_id, "stage": Stage.BRIEF.value}


@v1.put("/projects/{pid}/preview", tags=["artifacts"],
        summary="Re-bind a drifted export to the preview path and rebuild")
def rebind(pid: str) -> dict[str, Any]:
    """Repair a preview whose export was built for a different path.

    PUT because it is idempotent: it makes the export agree with its path, and
    asking again when they already agree changes nothing and rebuilds nothing.

    Two things must agree: `basePath` in next.config.ts, which Next uses for its
    own `_next/…` URLs, and the prefix on every `/assets/…` src in the section
    sources, because `next/image` with `unoptimized` does not prepend basePath.

    They drift independently and silently. A Cloudflare deploy rewrote both back
    to root-relative twice, and each time the preview returned a page whose
    stylesheets loaded and whose every image 404'd — which looks like a broken
    build rather than a mismatched one.
    """
    run = _run_for(pid)
    _not_in_studio(pid)
    if pid in _ADVANCING:
        raise HTTPException(409, "this project is advancing — wait for a gate")
    from sparrow import agent_build
    try:
        agent_build.refuse_office_build()
    except agent_build.OfficeBuildRefused as e:
        raise HTTPException(409, str(e))

    changed = steps.rebind_preview(run)
    built = False
    if changed["config"] or changed["sections"]:
        try:
            # Workspaces no longer carry node_modules by default (an agent
            # build never needed them here); a repair installs on demand.
            if not (run.workspace / "node_modules").is_dir():
                steps.install_deps(run.workspace)
            subprocess.run([shutil.which("pnpm") or "pnpm", "build"], cwd=run.workspace,
                           check=True, capture_output=True, timeout=900)
            built = True
        except RuntimeError as e:
            raise HTTPException(503, f"re-bound, but cannot rebuild here: {e}")
        except subprocess.CalledProcessError as e:
            raise HTTPException(
                500, f"re-bound, but the rebuild failed: "
                     f"{(e.stderr or b'').decode()[-600:]}")
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "re-bound, but the rebuild timed out")

    return {"project_id": pid, "rebuilt": built,
            "config_rebound": changed["config"],
            "sections_rebound": changed["sections"],
            "preview_bound": steps.preview_bound(run)}


def _encode_cursor(row: dict[str, Any]) -> str:
    raw = json.dumps([row["updated_at"], row["project_id"]]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[float, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        updated_at, pid = json.loads(raw)
        return float(updated_at), str(pid)
    except (ValueError, TypeError):
        raise HTTPException(400, "cursor is not one this API issued — "
                                 "pass back `next_cursor` exactly as it was given")


@v1.get("/projects", tags=["projects"], summary="List projects, newest first, a page at a time")
def list_projects(limit: int = Query(50, ge=1, le=200),
                  cursor: str | None = None,
                  user: auth.User = Depends(_guard)) -> dict[str, Any]:
    """`{items, next_cursor}`. Pass `next_cursor` back as `cursor` for the next
    page; it is null on the last one.

    A keyset cursor — the (updated_at, id) of the last row seen — rather than
    an offset: a project touched while someone pages moves to the top, and an
    offset would then skip one row and show another twice.
    """
    rows = _project_rows(user)
    if cursor:
        after = _decode_cursor(cursor)
        rows = [r for r in rows if (r["updated_at"], r["project_id"]) < after]
    page = rows[:limit]
    more = len(rows) > limit
    return {"items": page, "next_cursor": _encode_cursor(page[-1]) if more else None}


def _project_rows(user: auth.User) -> list[dict[str, Any]]:
    """The projects this user may see: their own, and any shared read-only.

    One unreadable project must not take down the list.

    Blackboards written before a schema change do not validate against the current
    models — `Color.name` and the three font roles were both added mid-flight. A
    listing endpoint that 500s because one old record exists is worse than one that
    reports the record as unreadable.
    """
    out = []
    for f in _boards(user, shared=True):
        d = f.parent
        # Checked before anything is read from the project: a row the user may
        # not see must not cost a blackboard parse or a preview check either.
        if not auth.PID.fullmatch(d.name) or not auth.may_read(user, d):
            continue
        # The DIRECTORY name, never bb.project_id. Every URL in this API is
        # keyed by the directory, and a project copied from another carries the
        # original's id inside its blackboard — `_assetgate-live` says
        # "crossborder-e2e" and the listing showed two rows with one id, either
        # of which navigated to the wrong project.
        changed = _site_changed_at(d.name)
        row: dict[str, Any] = {
            "project_id": d.name,
            # An edit in the studio changes the site, not the blackboard.
            "updated_at": max(f.stat().st_mtime, changed or 0),
            # What the UI needs to decide whether a card is clickable at all.
            # Once handed to the studio the site is in the workshop, and there
            # is no export here: looking only here called every finished site
            # unbuilt.
            "has_preview": changed is not None or (d / "workspace/out/index.html").is_file(),
            # The first version is finished and the studio has it. `stage` stays
            # wherever the pipeline left it, often "verify".
            "in_studio": changed is not None,
            # Goes on the end of the picture's URL, so an edited site's card
            # is not yesterday's picture from the browser's cache.
            "thumb_version": int(changed or 0),
            # Its own address, never the console's. Good for a day or two, so
            # read it afresh rather than keeping it.
            "preview_url": preview_link.url(d.name),
            # Present is not the same as usable: an export built for a different
            # path serves a page whose images all 404. False here means the UI
            # should offer PUT /v1/projects/{id}/preview, not an iframe.
            "preview_bound": steps.preview_bound(_run_for(d.name))
            if (d / "workspace/out/index.html").is_file() else True,
            # Whether GET /projects/{id}/thumb can answer without launching a
            # browser. The console shows a card image either way; this only
            # tells it whether the first paint will be instant.
            "thumb_ready": (d / "shots" / ("studio-thumb.jpg" if changed is not None
                                           else "thumb.png")).is_file(),
            # Whether a run is executing on this server right now. Without it
            # the console showed "Stopped at sources" over a run that was in
            # the middle of extracting sources.
            "running": d.name in _ADVANCING,
            # False on a project shared read-only by someone else: the console
            # shows it, and offers nothing that would change it.
            "owned": auth.is_owner(user, d),
            "public_read": auth.read_access(d)["public_read"],
        }
        try:
            bb = Blackboard.model_validate_json(f.read_text())
        except Exception as e:
            # Blackboards written before a schema change do not validate against
            # the current models. A listing that 500s because one old record
            # exists is worse than one that reports the record as unreadable.
            row |= {"readable": False,
                    "reason": f"{type(e).__name__}: schema drift — "
                              f"written by an older version"}
            out.append(row)
            continue
        brief = bb.brief
        row |= {
            "readable": True,
            "product_name": (brief.product_name if brief else "") or "",
            "category": brief.category if brief else "",
            # The stage the run would actually RESUME at, not the raw field.
            # A project written before the stage was recorded carries the
            # default "brief" while having a finished site on disk, and a UI
            # that believes it offers to start a run that is already done.
            "stage": (bb.stage if bb.stage != Stage.BRIEF.value
                      else _infer_stage(d, bb).value),
            "version": bb.version,
            "sections": len(bb.sections),
            "built": sum(1 for x in bb.sections if x.status is BuildStatus.BUILT),
            "has_design_system": bb.design_system is not None,
            "assets": len(bb.assets),
        }
        out.append(row)
    # Most recently touched first: a list of a dozen projects in directory order
    # buries the one the user was just working on. The id breaks ties, so the
    # order is total and a cursor never lands between two equal rows.
    out.sort(key=lambda r: (r["updated_at"], r["project_id"]), reverse=True)
    return out


class BriefPatch(BaseModel):
    """A correction to the brief on a project that is already past gate 1."""

    product_name: str

    model_config = {"json_schema_extra": {"examples": [
        {"product_name": "voiceowl.ai"}]}}


@v1.patch("/projects/{pid}/brief", tags=["projects"],
          summary="Correct the brief after gate 1 has closed")
def patch_brief(pid: str, body: BriefPatch) -> dict[str, Any]:
    """Settle a name on a project that has already been built.

    Gate 1 is where the name is normally settled, and `record_product_name` is
    reachable only while that gate is open. Every project built before the name
    existed is therefore stuck with `product_name: ""` and no way to correct it
    except a full re-run — which is the wrong price for one string.

    §4 already has the shape for this: a brief is a document that gets revised,
    and a revision is recorded with what it superseded rather than appended
    beside the old value. `record_product_name` writes through the store, so the
    correction lands in the decision log like any other transition.

    Fixing the name is not enough on its own. Imagery generated before the
    correction still shows whatever the curator guessed, so follow this with
    POST …/rebuilds naming those assets — the response says which ones carry a
    brand.
    """
    run = _run_for(pid)
    if pid in _ADVANCING:
        raise HTTPException(409, "this project is advancing — wait for a gate")
    try:
        name = steps.record_product_name(run, body.product_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.project(PROJECTS / pid)
    return {"project_id": pid, "product_name": name,
            "next": "imagery generated before this still shows the old name — "
                    f"POST {V1}/projects/{pid}/rebuilds with the assets that carry a brand"}


class ProjectPatch(BaseModel):
    """Who else may look. `public_read: true` shares the project read-only with
    every signed-in user — the demo case: an interviewer with a viewer account
    sees the finished site, its gates and its log, and can change nothing."""

    public_read: bool

    model_config = {"json_schema_extra": {"examples": [{"public_read": True}]}}


@v1.patch("/projects/{pid}", tags=["projects"],
          summary="Share a project read-only with every signed-in user, or stop")
def patch_project(pid: str, body: ProjectPatch,
                  user: auth.User = Depends(_guard)) -> dict[str, Any]:
    d = PROJECTS / pid
    # `_guard` has already refused anyone but the owner; the owner recorded is
    # kept as it is, so a legacy project gets its owner written down here.
    owner = auth.read_access(d)["owner"] or user.sub
    auth.write_access(d, owner, public_read=body.public_read)
    db.project(d)
    return {"project_id": pid, "public_read": body.public_read}


@v1.get("/projects/{pid}", tags=["projects"], summary="Blackboard, stage, spend and recent log")
def get_project(pid: str) -> dict[str, Any]:
    run = _run_for(pid)
    bb = Blackboard.model_validate_json(run.blackboard_path.read_text())
    live = _LIVE.get(pid)
    return {
        "project_id": pid,
        "stage": run.stage.value,
        "advancing": pid in _ADVANCING,
        # Seconds since the in-flight run last reported anything; null when
        # nothing is running. The client decides what counts as stuck.
        "silent_for": (round(time.monotonic() - live.last_event_at) if live else None),
        # Real spend: pipeline calls plus every agent call, studio turns included
        # (`_real_spend`). The breakdown says where it went.
        "spent": _real_spend(pid)["total"],
        "spent_breakdown": _real_spend(pid),
        "awaiting_gate": run.pending.gate.value if run.pending else None,
        # Handed to the studio: the workshop's copy is the live site, and the
        # pipeline no longer runs on this project.
        "in_studio": _in_studio(pid),
        # A link opened in a new tab has no card to say this; the console
        # needs it to show the built site instead of "Building preview…".
        "has_preview": _in_studio(pid) or (PROJECTS / pid / "workspace/out/index.html").is_file(),
        "preview_url": preview_link.url(pid),
        "blackboard": bb.model_dump(mode="json"),
        "log": [{"stage": e.stage.value, "kind": e.kind, "message": e.message,
                 "cost": e.cost} for e in run.log[-60:]],
    }


@v1.post("/projects/{pid}/runs", tags=["run"], status_code=202,
         summary="Start a run to the next gate (202 + Location of the run)")
def start_run(pid: str, response: Response,
              user: auth.User = Depends(_guard)) -> dict[str, Any]:
    """Run until the next gate, on a server thread. Returns at once.

    202 Accepted with `Location: /v1/projects/{id}/runs/{rid}`: the run is a
    resource, and its progress is `GET {Location}/events` (SSE — replay, then
    the live tail). The thread does not depend on anyone listening, so closing
    a tab does not throw away work already paid for.

    If a run is already in flight this answers 200 with THAT run instead of
    starting another. There is one generator over the stages, so nothing is
    written or billed twice — and a 409 here is what once left the console
    unable to show a run it had not started.
    """
    run = _run_for(pid)
    _not_in_studio(pid, advancing=True)
    live = _LIVE.get(pid)
    if live is not None:
        # Attaching costs nothing, so neither limit below applies to it.
        response.status_code = 200
    else:
        with _MONEY:
            _check_open()
            busy = [l for l in _LIVE.values() if not l.done and l.user == user.sub]
            if len(busy) >= limits.max_parallel_runs():
                raise limits.too_many(
                    limits.Budget("parallel", limits.max_parallel_runs(), 60), 30,
                    f"one run at a time — {busy[0].pid!r} is still running. Wait for "
                    "its gate, or stop it, before starting another")
            try:
                _check_money(user)
                _check_media(user)
            except HTTPException as e:
                if not _may_finish(user, pid):
                    if _underway(pid):
                        e.detail += (" One unfinished site a day may be completed past the "
                                     "limit, and today that was another one.")
                    raise
            first = _mark_site(pid, "started_at")
            if first:
                _tell_build(pid, "started")
            live = _Live(pid, run, user=user.sub).start()
    view = _run_view(live)
    response.headers["Location"] = view["links"]["self"]
    return view


@v1.get("/projects/{pid}/runs/{rid}", tags=["run"],
        summary="One run: running or finished (`current` = the one running now)")
def get_run(pid: str, rid: str) -> dict[str, Any]:
    _run_for(pid)  # 404 on an unknown project
    live = _find_run(pid, rid)
    if live is None:
        raise HTTPException(404, "nothing is running for this project" if rid == "current"
                            else f"no run {rid!r} — only the project's latest run is kept")
    return _run_view(live)


@v1.get("/projects/{pid}/runs/{rid}/events", tags=["run"],
        summary="A run's events: everything so far, then the live tail (SSE)")
def run_events(pid: str, rid: str) -> StreamingResponse:
    """Read-only: this never starts a run.

    By id, a finished run replays its whole history and ends — so a leg that
    reached its gate before the client subscribed is still seen in full.
    `current` with nothing running ends at once with `event: end`, and the
    caller should read GET /v1/projects/{id} for where the project is parked.
    GET, so a plain EventSource can use it.
    """
    _run_for(pid)  # 404 on an unknown project
    live = _find_run(pid, rid)
    if live is None:
        if rid != "current":
            raise HTTPException(404, f"no run {rid!r} — only the project's latest run is kept")

        def nothing():
            yield "event: end\ndata: {}\n\n"
        return StreamingResponse(nothing(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})
    return _sse_response(_sse(live))


@v1.delete("/projects/{pid}/runs/{rid}", tags=["run"], status_code=202,
           summary="Stop a run, and any agent turn, now")
def stop_run(pid: str, rid: str) -> dict[str, Any]:
    """Stop a running leg, studio turn or follow-up. 202: the stop is asked
    for here and happens at the run's next event.

    The only way to stop a run used to be killing the server, and that left an
    orphaned worker serving stale state on the same port — which then ran a
    design stage nobody asked for. The run itself is cooperative: it stops at
    the next event it reports, so no stage is cut off halfway through a write,
    and the next POST …/runs resumes from the same stage.

    The agent is not cooperative and does not need to be. Its turn runs in the
    workshop, on a thread built to outlive whoever was listening, so flagging
    the run alone left a build spending for minutes after "stopped" and holding
    the lock the resumed build then hit as 409. The workshop turn is cancelled
    outright and its edits rolled back. That is why `current` also stops a
    studio turn that has no pipeline run behind it.
    """
    _run_for(pid)  # 404 on an unknown project
    live = _LIVE.get(pid)
    if rid != "current" and (live is None or live.id != rid):
        raise HTTPException(409, f"run {rid!r} is not running")
    if live is not None:
        live.run.stop_requested = True
    edit, agent = _EDITS.get(pid), False
    if edit is not None and edit.waiting:
        edit.stopped = agent = True         # still in the line: it never starts
    else:
        try:
            agent = Workshop().cancel(pid)
        except (WorkshopError, OSError, httpx.HTTPError):
            pass                # no workshop configured, or it is down: nothing to cancel
    if live is None and not agent:
        raise HTTPException(409, "nothing is running for this project")
    return {"project_id": pid, "run_id": live.id if live else None,
            "stopping": True, "agent_stopped": agent,
            "note": ("the agent's turn was stopped and its edits discarded; "
                     if agent else "") + ("the run stops at its next event"
                                          if live is not None else "")}


def _legacy_urls(pid: str, value: Any) -> Any:
    """Bring a gate persisted before /v1 up to date on the way out.

    An open gate is saved with its options (`pending.json`) and restored on
    restart, so a project paused at a gate when this API moved to /v1 still
    carries `/projects/{id}/specimens/…` and `post_file_to` from before. Those
    are rewritten here rather than migrated on disk: a read cannot corrupt a
    project. The preview path is left alone — it never moved.
    """
    old = f"/projects/{pid}/"
    if isinstance(value, str):
        if value.startswith(old) and not value.startswith(f"{old}preview"):
            return V1 + value
        return value
    if isinstance(value, list):
        return [_legacy_urls(pid, v) for v in value]
    if isinstance(value, dict):
        return {("put_file_to" if k == "post_file_to" else k): _legacy_urls(pid, v)
                for k, v in value.items()}
    return value


@v1.get("/projects/{pid}/gate", tags=["run"], summary="What the run is waiting for, and the options")
def get_gate(pid: str) -> dict[str, Any]:
    run = _run_for(pid)
    if run.pending is None:
        return {"awaiting": False}
    r = run.pending
    return {"awaiting": True, "gate": r.gate.value, "question": r.question,
            "options": _legacy_urls(pid, r.options),
            "artifacts": _legacy_urls(pid, r.artifacts)}


@v1.post("/projects/{pid}/gate/answers", tags=["run"], summary="Answer the open gate")
def answer_gate(pid: str, body: GateAnswer) -> dict[str, Any]:
    run = _run_for(pid)
    if run.pending is None:
        raise HTTPException(409, "no gate is open")
    if run.pending.gate is Stage.GATE_BRIEF:
        try:
            name = steps.record_product_name(run, body.product_name or "")
        except ValueError as e:
            raise HTTPException(400, str(e))
        run.resolve({"product_name": name})
        return {"stage": run.stage.value, "product_name": name}
    if run.pending.gate is Stage.GATE_ASSETS:
        try:
            # Content first: an asset error must not silently discard the real
            # facts the user just typed about their own business.
            replaced = steps.record_content_answers(run, body.content or {})
            plan = steps.record_asset_decisions(run, body.assets or {})
        except ValueError as e:
            raise HTTPException(400, str(e))
        run.resolve({"assets": {a["id"]: a["decision"] for a in plan}})
        return {"stage": run.stage.value,
                "decisions": {a["id"]: a["decision"] for a in plan},
                "content_answered": replaced}
    if run.pending.gate is Stage.GATE_DESIGN:
        # "None of these" sends the run back to DESIGN with the note as guidance,
        # so a rejection produces new directions rather than the same three.
        if str(body.choice) in {"other", "-1"}:
            if not (body.note or "").strip():
                raise HTTPException(
                    400, "say what to change — 'darker', 'warmer', 'less green'")
            (PROJECTS / pid / "redirect.txt").write_text(body.note.strip())
            run.set_pending(None)
            run.stage = Stage.DESIGN
            return {"stage": run.stage.value, "regenerating": True}
        try:
            steps.adopt_direction(run, int(body.choice))
        except (ValueError, TypeError, IndexError):
            raise HTTPException(400, "choice must be a direction index, or 'other'")
    run.resolve({"choice": body.choice, "note": body.note})
    return {"stage": run.stage.value}


class Rebuild(BaseModel):
    """Re-make named parts of a finished project, without re-running the run."""

    sections: list[str] = []
    assets: list[str] = []
    # Where the next run picks up. Only the three stages that consume what
    # is ALREADY on the blackboard are allowed: `sources` re-fetches every
    # reference site and `design` re-proposes directions, which is a whole run's
    # cost and a gate the user already answered.
    stage: str = "build"

    model_config = {"json_schema_extra": {"examples": [
        {"sections": ["nav", "footer"], "stage": "build"},
        {"assets": ["hero-1"], "sections": ["hero"], "stage": "assets"}]}}


REBUILDABLE = {Stage.ASSETS, Stage.BUILD, Stage.VERIFY}


@v1.post("/projects/{pid}/rebuilds", tags=["run"],
         summary="Reset named sections or assets for re-making, from a later stage")
def rebuild(pid: str, body: Rebuild) -> dict[str, Any]:
    """The user-facing half of resume.

    A rebuild is a request to re-make named parts. It resets them and moves the
    stage pointer; it does not start anything, so the work itself is the next
    POST …/runs — which keeps every paid action behind one route.

    `step_build` keeps a section it has already built and `step_assets` keeps an
    asset it has already produced — both deliberately, because re-running either
    stage on a finished project pays again for what is already on disk. Neither
    had any way to say "but re-make this one", so a correction to a single
    section meant either a full re-run or hand-editing the workspace, and
    hand-editing the workspace puts the blackboard and the site out of sync with
    nothing to detect it.

    This is also the smallest correct path for identity landing on a project
    that is already built: settle the name at gate 1, upload the logo at the
    material gate, then reset the two chrome sections and rebuild from `build`.
    Two builder calls rather than a pipeline.
    """
    run = _run_for(pid)
    _not_in_studio(pid)
    if pid in _ADVANCING:
        raise HTTPException(409, "this project is advancing — wait for a gate")
    if run.pending is not None:
        raise HTTPException(409, f"answer the open gate first ({run.pending.gate.value})")
    try:
        stage = Stage(body.stage)
    except ValueError:
        raise HTTPException(400, f"unknown stage {body.stage!r}")
    if stage not in REBUILDABLE:
        raise HTTPException(
            400, f"{stage.value} re-derives from the sources and costs a whole run. "
                 f"Rebuild from one of: {', '.join(sorted(s.value for s in REBUILDABLE))}")
    try:
        assets = steps.reset_assets(run, body.assets) if body.assets else []
        sections = steps.reset_sections(run, body.sections) if body.sections else []
    except ValueError as e:
        raise HTTPException(400, str(e))
    run.stage = stage
    return {"stage": stage.value, "sections_reset": sections,
            "assets_reset": assets,
            "next": f"POST {V1}/projects/{pid}/runs"}


@v1.get("/projects/{pid}/directions", tags=["run"], summary="The three design directions proposed at gate 2")
def directions(pid: str) -> list[dict[str, Any]]:
    p = PROJECTS / pid / "directions.json"
    if not p.exists():
        raise HTTPException(404, "no directions proposed yet")
    return json.loads(p.read_text())


@v1.get("/projects/{pid}/assets", tags=["run"],
        summary="Every image this run needs, and what has been decided for each")
def asset_plan(pid: str) -> list[dict[str, Any]]:
    """The per-image plan the asset gate is asking about.

    Available before the gate is answered and after, so an interface can show
    what was chosen without keeping its own copy.
    """
    run = _run_for(pid)
    # Merged, not loaded: a project finished before a slot existed would
    # otherwise never show it. The voice-ai site was built before the logo slot
    # and its saved plan has no nav-logo in it.
    plan = steps.merged_plan(run) if (run.dir / "blueprints").is_dir() else []
    if not plan:
        raise HTTPException(404, "no asset plan yet — the run has not reached "
                                 "the asset gate")
    return plan


@v1.put("/projects/{pid}/assets/{asset_id}", tags=["run"],
        summary="Upload the user's own image for one asset")
async def upload_asset(pid: str, asset_id: str,
                       file: UploadFile = File(...)) -> dict[str, Any]:
    """The user's real material, entering the run.

    PUT: the slot has one file, and putting another replaces it.

    Put the file FIRST, then answer the gate with `"upload"` for this asset —
    answering `upload` with no file is refused rather than quietly falling back
    to a generated image, because a silent fallback is exactly how every site in
    this category ends up filled with pictures nobody chose.

    The file is stored untouched. `step_assets` restyles a COPY of it to the
    chosen design direction and checks the restyle for text fidelity; if the
    model invented words, the restyle is discarded and this original ships
    instead. CLAUDE.md §7 — it is still a picture of their real product, so text
    it gains is a claim they never made.
    """
    run = _run_for(pid)
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty upload")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, f"image is larger than {MAX_UPLOAD // 1_000_000}MB")
    try:
        entry = steps.record_upload(run, asset_id, file.filename or "upload.png", data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"asset_id": asset_id, "stored": entry["upload"], "bytes": len(data),
            "next": "answer the asset gate with this asset set to 'upload'"}


@v1.post("/projects/{pid}/images", tags=["run"], status_code=201,
         summary="Add another of the user's own images, beyond the planned slots")
async def add_owner_image(pid: str, caption: str = Form(...),
                          file: UploadFile = File(...),
                          as_is: bool = Form(False)) -> dict[str, Any]:
    """More real material than the plan had slots for, captioned by the owner.

    Answered `upload` already — or `as_is` when the owner says the picture is
    already public, which ships it untouched (no scrub, no restyle). Either can
    be changed at the gate like any slot. Can be posted with the prompt, before
    the run has planned anything.
    """
    run = _run_for(pid)
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty upload")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, f"image is larger than {MAX_UPLOAD // 1_000_000}MB")
    try:
        entry = steps.add_owner_image(run, file.filename or "upload.png", data, caption,
                                      as_is=as_is)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"asset_id": entry["id"], "stored": entry["upload"], "bytes": len(data)}


@app.get("/showcase/{name}", tags=["artifacts"], dependencies=[Depends(_ip_limit)],
         summary="Where a site on the landing page can be opened, no sign-in")
def showcase_site(name: str) -> dict:
    """Only the names in `SPARROW_SHOWCASE`. The address opens that one built
    site, read-only, like any other preview link, and nothing else of the project."""
    pid = preview_link.showcase().get(name)
    url = (preview_link.url(pid) if pid and auth.PID.fullmatch(pid)
           and (PROJECTS / pid / "blackboard.json").is_file() else None)
    if url is None:
        raise HTTPException(404, "no such showcase site")
    return {"url": url}


# HEAD as well as GET. A frontend checking "is there a preview here?" before
# rendering an iframe sends HEAD, and Starlette answers a GET-only route with
# 405 — which reads as "broken" rather than "not built yet". FastAPI derives the
# HEAD response from the GET handler, so the body is never sent.
@app.api_route("/projects/{pid}/preview/{path:path}", methods=["GET", "HEAD"],
               tags=["artifacts"], dependencies=[Depends(_ip_limit), Depends(_may_preview)],
               summary="The built site, static — drop in an iframe")
def preview(request: Request, pid: str, path: str = "") -> Any:
    """Serve the static export under a per-project prefix.

    The export is built for a site root, so its HTML asks for `/_next/static/…`
    and `/assets/…` absolutely. Served at `/projects/{id}/preview/` those all 404
    and the page renders as unstyled text with no images — which looks like the
    build failed rather than like the paths are wrong.

    So root-absolute references in HTML are rewritten to the prefix on the way
    out. Protocol-relative and absolute URLs are left alone. Rewriting on serve
    rather than setting Next's assetPrefix at build time keeps the export
    portable: the same `out/` can be dropped on any host without a rebuild.
    """
    if _in_studio(pid):
        return _studio_preview(pid, path, request.headers.get("range"))
    base = (PROJECTS / pid / "workspace" / "out").resolve()
    target = (base / (path or "index.html")).resolve()
    if not target.is_relative_to(base):            # no traversal out of the export
        raise HTTPException(403, "outside the preview root")
    if target.is_dir():
        target = target / "index.html"
    if not target.exists():
        raise HTTPException(404, path)

    if target.suffix.lower() not in {".html", ".htm"}:
        return FileResponse(target)

    # No rewriting: the export is built with basePath set to this path, so Next
    # already emits the prefix everywhere — including inside the RSC payload,
    # which an HTML rewrite cannot reach.
    return FileResponse(target)


@v1.get("/projects/{pid}/files/{path:path}", tags=["artifacts"],
        summary="A produced asset, from the moment it exists")
def produced_file(pid: str, path: str) -> FileResponse:
    """Serve `workspace/public/<path>` — the blackboard's `Asset.path` resolves
    here directly.

    Distinct from `/preview/`, which serves the static EXPORT. The export is
    written by BUILD, so for the whole of the assets stage — the minutes in
    which images and a video are actually being generated — every
    `/preview/assets/…` URL 404s, and a console showing "hero-1 generated ✓"
    beside an empty box is telling the truth and looking like a lie. The
    file the stage wrote is in `public/`; this serves it from there.
    """
    base = (PROJECTS / pid / "workspace" / "public").resolve()
    target = (base / path).resolve()
    if not str(target).startswith(str(base)) or not target.is_file():
        raise HTTPException(404, path)
    return FileResponse(target, headers={"Cache-Control": "public, max-age=3600"})


@v1.get("/projects/{pid}/specimens/{name}", tags=["artifacts"],
        summary="A rendered design direction, or the source palettes")
def specimen(pid: str, name: str) -> FileResponse:
    base = (PROJECTS / pid / "specimens").resolve()
    target = (base / name).resolve()
    if not str(target).startswith(str(base)) or not target.exists():
        raise HTTPException(404, name)
    return FileResponse(target)


@v1.get("/projects/{pid}/shots/{name:path}", tags=["artifacts"], summary="A capture")
def shot(pid: str, name: str) -> FileResponse:
    # `{name:path}`, not `{name}`: the captures live one level down in
    # `shots/sections/`, and a plain path parameter stops at the slash, so
    # every section shot 404'd and the console fell back to iframing the
    # whole export. The resolve/startswith check below is what keeps the
    # wider match from being a traversal.
    base = (PROJECTS / pid / "shots").resolve()
    target = (base / name).resolve()
    if not str(target).startswith(str(base)) or not target.exists():
        raise HTTPException(404, name)
    return FileResponse(target, headers={"Cache-Control": "public, max-age=31536000"})


@v1.get("/projects/{pid}/thumb", tags=["artifacts"],
        summary="A small still of the built page, rendered once and cached")
def thumb(pid: str) -> FileResponse:
    """The home screen's card image.

    The console used to thumbnail a project by iframing its real export at
    desktop width and scaling it down. That is a full Next.js site per card —
    React and Motion hydrating, fonts, images — and the listing shows every
    project at once, so opening the home screen booted nineteen websites and
    the tab stopped responding. A card wants a picture, so serve a picture.

    Rendered from the export on first request and cached on disk next to the
    other captures, so this costs one Playwright launch per project ever and
    nothing at all on repeat visits.
    """
    d = PROJECTS / pid
    # A site in the workshop is photographed there; see `_studio_thumb`.
    if _in_studio(pid):
        return _studio_thumb(pid)
    cached = d / "shots" / "thumb.png"
    headers = {"Cache-Control": "public, max-age=86400"}
    if cached.is_file():
        return FileResponse(cached, headers=headers)

    # NOT `shots/sections/desktop-s00.png`, tempting as it is. Section zero is
    # the nav — a 1440x90 strip — and a card is a 16:10 box, so object-cover
    # scales that strip to fill the height and the card shows four enormous
    # letters of a menu item. Every section shot is a crop of its own section
    # at its own aspect ratio; none of them is a picture of the page. Render
    # the viewport instead, once, and cache it.

    out = d / "workspace" / "out"
    if not (out / "index.html").is_file():
        raise HTTPException(404, f"{pid} has no built export to shoot")

    from sparrow.capture import thumbnail
    with _THUMB:
        try:
            if not cached.is_file():
                thumbnail(out, cached)
        except Exception as e:
            raise HTTPException(503, f"could not render a thumbnail: {e}") from e
    return FileResponse(cached, headers=headers)


# One at a time: the home screen asks for every card at once, and each picture
# is a browser launch.
_THUMB = threading.Lock()


def _studio_thumb(pid: str) -> FileResponse:
    """Taken by the workshop, which holds the live site, and kept until the site
    changes. The listing's `thumb_version` changes with it, so a browser that
    kept the old picture asks again."""
    d = PROJECTS / pid
    cached = d / "shots" / "studio-thumb.jpg"

    def fresh() -> bool:
        return (cached.is_file()
                and cached.stat().st_mtime >= (d / "studio.json").stat().st_mtime)

    with _THUMB:
        if not fresh():
            # Dated from before the shot: a change during it makes it stale.
            began = time.time()
            try:
                picture = _workshop().still(pid)
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(picture)
                os.utime(cached, (began, began))
            except (WorkshopError, httpx.HTTPError, HTTPException, OSError) as e:
                if not cached.is_file():
                    raise HTTPException(503, f"no picture of this site right now: {e}") from e
                # The last picture beats none; not kept, so it is tried again.
                return FileResponse(cached, headers={"Cache-Control": "no-store"})
    return FileResponse(cached, headers={"Cache-Control": "private, max-age=86400"})


@v1.get("/projects/{pid}/logs", tags=["artifacts"],
        summary="Replay a project's log — every request, stage and model call")
def logs(pid: str, kind: str | None = None, limit: int = 500) -> dict[str, Any]:
    kinds = {k.strip() for k in kind.split(",")} if kind else None
    return {"project_id": pid, "events": telemetry.read_run(pid, kinds, limit)}


@v1.get("/projects/{pid}/logs/summary", tags=["artifacts"],
        summary="What a run cost, broken down by agent")
def logs_summary(pid: str) -> dict[str, Any]:
    return telemetry.summarise_run(pid)


# ── studio ──────────────────────────────────────────────────────────────────
# Editing a finished site happens in the workshop (`sparrow.workshop`), never
# here: the office holds the keys and the workshop runs model-written code. The
# office hands the project over once, mints the agent a project-bound token for
# the LLM gateway (a separate process — `sparrow.gateway`), and relays what
# comes back.

class StudioTurn(BaseModel):
    message: str


def _studio_failed(pid: str, ev: dict) -> None:
    """A studio turn that ended in an error the owner did not ask for."""
    if ev.get("kind") == "error" and not ev.get("stopped"):
        telemetry.emit(telemetry.Event(time.time(), "error",
                                       f"studio turn failed: {str(ev.get('text', ''))[:300]}",
                                       project=pid))


def _workshop() -> Workshop:
    try:
        return Workshop()
    except WorkshopError as e:
        raise HTTPException(e.status, e.detail)


def _studio_ready(pid: str) -> Run:
    run = _run_for(pid)
    if pid in _ADVANCING:
        raise HTTPException(409, "this project is still being generated")
    if not (run.workspace / "package.json").is_file():
        raise HTTPException(409, "this project has no generated site yet")
    return run


def _in_studio(pid: str) -> bool:
    """Has this project been handed to the workshop? Its copy is then the live one."""
    return (PROJECTS / pid / "studio.json").is_file()


def _site_changed_at(pid: str) -> float | None:
    """When a site in the studio last changed; None if it is not there."""
    try:
        return (PROJECTS / pid / "studio.json").stat().st_mtime
    except OSError:
        return None


def _not_in_studio(pid: str, advancing: bool = False) -> None:
    """Refuse pipeline work on a project the studio has taken over.

    After handover the workshop holds the site the owner is editing. A
    pipeline stage resumed here would rewrite the office's stale copy and the
    two would silently fork — the owner's studio edits on one side, the
    regenerated sections on the other.
    """
    # An agent-designed site is in the workshop from BUILD on, and its VERIFY
    # works there too — advancing through verify and the preview gate is the
    # pipeline finishing, not forking.
    from sparrow import agent_build
    if (advancing and agent_build.agent_designed(PROJECTS / pid)
            and _run_for(pid).stage in (Stage.VERIFY, Stage.GATE_PREVIEW)):
        return
    if _in_studio(pid):
        raise HTTPException(409, "this site is being edited in the studio; "
                                 "the pipeline no longer runs on it")


def _studio_preview(pid: str, path: str, range_: str | None = None) -> Response:
    try:
        store.valid_pid(pid)
        r = _workshop().preview(pid, path, range_)
    except (WorkshopError, store.StoreError) as e:
        if getattr(e, "status", None) == 404:      # an address outside this site
            raise HTTPException(404, "no such page")
        raise HTTPException(502, f"studio preview unavailable: {e}")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"studio preview unavailable: {type(e).__name__}")
    if r.status_code >= 400 and r.status_code != 416:
        raise HTTPException(r.status_code, path)
    # The workshop's answer to a Range request is relayed as it came: 206 with
    # its Content-Range, or 416 for a range past the end. Rewriting it as a
    # 200 is what kept every generated video from playing.
    headers = {"Cache-Control": "no-store",       # the same URL changes with every edit
               "Accept-Ranges": "bytes"}
    for name in ("content-range",):
        if name in r.headers:
            headers[name] = r.headers[name]
    return Response(r.content, status_code=r.status_code,
                    media_type=r.headers.get("content-type"), headers=headers)


def _handover(pid: str, run: Run, ws: Workshop) -> None:
    """Make sure the workshop holds the project and knows what it is."""
    if ws.ensure(pid, run.workspace) or not _in_studio(pid):
        # Build output is never shipped, so the workshop builds its own before
        # the preview starts pointing at it.
        ws.build(pid)
        (PROJECTS / pid / "studio.json").write_text(json.dumps(
            {"handed_over_at": time.time(), "workshop": ws.url}))
    bb = Blackboard.model_validate_json(run.blackboard_path.read_text())
    from sparrow import agent_build
    ws.put_dossier(pid, agent_build.dossier_for(run, bb) if agent_build.agent_designed(run.dir)
               else dossier.render(bb, steps.load_content(run), f"/projects/{pid}/preview"))


def _relay(e: WorkshopError) -> HTTPException:
    return HTTPException(e.status if e.status < 500 else 502, e.detail)


class _Edit:
    """One studio edit in progress, from the check that let it start to its end.

    The turn runs on in the workshop when its listener goes away, spending all
    the while, so its events are read here on a thread of their own: only the
    turn ending ends the edit. That is what "one at a time" is counted on.
    """

    WATCH_SECONDS = 10.0

    def __init__(self, pid: str, user: str) -> None:
        self.pid = pid
        self.user = user
        self.spent_at_start = _real_spend(pid)["total"]
        self.over = False
        self.waiting = self.stopped = False
        self.outcome = ("done", "")
        self.ended = threading.Event()

    def spent(self) -> float:
        return max(0.0, _real_spend(self.pid)["total"] - self.spent_at_start)

    def end(self) -> None:
        self.ended.set()
        awake.BUILDS.leave(self, *self.outcome)
        if _EDITS.get(self.pid) is self:
            rooms.release(self.pid)
            _EDITS.pop(self.pid, None)

    def stream(self, run: Run, message: str, on_done=None) -> StreamingResponse:
        """Start the turn; answer with its events. A refusal is an HTTP error, or,
        when every place is taken and it had to wait first, an event."""
        q: queue.Queue = queue.Queue()
        moved, refused = threading.Event(), []

        def say(ahead: int) -> None:
            self.waiting = True
            q.put({"kind": "status", "text": "waiting for a free place, "
                   + (f"{ahead} ahead of you" if ahead else "you are next")})
            moved.set()

        def go() -> None:
            try:
                if not awake.BUILDS.enter(self, say, lambda: self.stopped,
                                          (self.pid, self.user, "edit")):
                    self.outcome = ("stopped", "")
                    q.put({"kind": "error", "stopped": True, "text": "Stopped before it began."})
                    return
                rooms.hold(self.pid)
                ws = _workshop()
                _handover(self.pid, run, ws)
                limits.mark_work(PROJECTS / self.pid, "edit")
                events = ws.turn(self.pid, message, gateway.TOKENS.issue(self.pid))
                first = next(events)
            except BaseException as e:  # noqa: BLE001 — told to whoever asked, one way or the other
                self.outcome = ("failed", str(e) or type(e).__name__)
                refused.append(_relay(e) if isinstance(e, WorkshopError) else e)
                if self.waiting:
                    said = getattr(refused[0], "detail", None) or str(e) or type(e).__name__
                    ev = {"kind": "error", "text": str(said)}
                    _studio_failed(self.pid, ev)
                    q.put(ev)
                return
            else:
                self.waiting = False
                threading.Thread(target=self._watch, args=(ws,),
                                 name=f"edit-watch:{self.pid}", daemon=True).start()
                moved.set()
                self._pump(first, events, q, on_done)
            finally:
                self.end()
                q.put(None)
                moved.set()

        threading.Thread(target=go, name=f"edit:{self.pid}", daemon=True).start()
        moved.wait()
        if refused and not self.waiting:
            raise refused[0]

        return StreamingResponse(_tail(q), media_type="text/event-stream")

    def _pump(self, first: dict, events, q: queue.Queue, on_done) -> None:
        try:
            for ev in itertools.chain([first], events):
                if self.over and ev.get("kind") == "error":
                    ev = {**ev, "text": "This edit was stopped because it cost far more than an "
                                        "edit should. Nothing from it was kept, and your site is "
                                        "as it was. Try asking for a smaller change."}
                _studio_failed(self.pid, ev)
                if ev.get("kind") == "error" and not (self.over or ev.get("stopped")) and limits.is_out():
                    ev = {**ev, "text": limits.OUT_OF_AI}
                if ev.get("kind") == "error":
                    self.outcome = ("stopped" if ev.get("stopped") else "failed", str(ev.get("text", "")))
                if ev.get("kind") == "done":
                    gateway.site_changed(self.pid)
                    if on_done is not None and not ev.get("reverted"):
                        on_done()
                q.put(ev)
        except Exception as e:  # noqa: BLE001 — whatever broke, the listener hears and the edit ends
            self.outcome = ("failed", str(e) or type(e).__name__)
            ev = {"kind": "error", "text": self.outcome[1]}
            _studio_failed(self.pid, ev)
            q.put(ev)

    def _watch(self, ws: Workshop) -> None:
        """Stop an edit that has cost more than any real one: the agent is stuck,
        or something it read is steering it. The workshop puts the site back."""
        cap = limits.edit_max()
        while cap and not self.ended.wait(self.WATCH_SECONDS):
            if self.spent() < cap:
                continue
            if not self.over:
                self.over = True
                from sparrow import alerts
                alerts.notify(f"edit:{self.pid}:{time.time():.0f}",
                              f"An edit passed ${cap:.0f} and was stopped",
                              f"{self.pid} had cost ${self.spent():.2f} in one edit.")
            try:
                ws.cancel(self.pid)
            except (WorkshopError, OSError, httpx.HTTPError):
                pass            # tried again next time; past the grace the gateway refuses


_EDITS: dict[str, _Edit] = {}

# A build older than this is not carried on by itself: its owner has gone, or the
# office was off for a reason.
CARRY_ON_WITHIN = 6 * 3600.0


def _carry_on(left: list[dict]) -> None:
    """The office was restarted. A build that waited keeps its turn; one that ran
    goes on from the stage it was at, once: if it is what stopped the office, it
    must not do so for ever. An edit is lost with the request that made it."""
    for job in left:
        pid = job["project_id"]
        attempt = job["attempt"] + bool(job["started"])
        if (job["kind"] != "build" or attempt > 2 or job["age"] > CARRY_ON_WITHIN
                or auth.is_blocked(job["user_id"]) or awake.closing()):
            continue
        try:
            with _MONEY:
                run = _run_for(pid)
                _not_in_studio(pid, advancing=True)
                if pid in _LIVE or run.pending is not None or run.stage is Stage.DONE:
                    continue
                _Live(pid, run, user=job["user_id"], attempt=attempt).start()
            print(f"queue: carrying on with {pid}", flush=True)
        except Exception as e:  # noqa: BLE001 — one that cannot must not hold up the next
            print(f"queue: could not carry on with {pid}: {type(e).__name__}: {e}", flush=True)


def _begin_edit(pid: str, user: auth.User) -> _Edit:
    """Let an edit start, or refuse it. One at a time per user, so an edit that
    crosses the cap is the only one that does: with several started together,
    each passed the check on the money the others were about to spend."""
    with _MONEY:
        _check_open()
        if pid in _EDITS:
            raise HTTPException(409, "an edit is already running on this site")
        busy = [e for e in _EDITS.values() if e.user == user.sub]
        if len(busy) >= limits.max_parallel_runs():
            raise limits.too_many(
                limits.Budget("parallel", limits.max_parallel_runs(), 60), 30,
                "You already have an edit running on another site. Wait for it to finish, "
                "or stop it, before starting this one")
        _check_money(user)
        edit = _EDITS[pid] = _Edit(pid, user.sub)
        return edit


_EARLY: dict[str, str] = {}     # user -> the project whose room was opened for them


@v1.post("/projects/{pid}/studio/room", tags=["studio"], status_code=204,
         summary="The owner is writing a request: have the site's container ready")
def studio_room(pid: str, user: auth.User = Depends(_guard)) -> Response:
    """A hint, so always 204. Nothing opens for somebody who could not send the
    request, for a second site of the same person, or in the last free place."""
    other = _EARLY.get(user.sub)
    if (rooms.on() and not awake.closing() and not _past_cap(user) and _in_studio(pid)
            and (other in (None, pid) or rooms.current(other) is None)
            and rooms.ready(pid, spare=1)):
        _EARLY[user.sub] = pid
    return Response(status_code=204)


@v1.post("/projects/{pid}/studio/turns", tags=["studio"],
         summary="Ask the studio agent to change the finished site (SSE stream)")
def studio_turn(pid: str, body: StudioTurn,
                user: auth.User = Depends(_guard)) -> StreamingResponse:
    """One request from the user, e.g. "add a pricing page".

    The first call hands the generated workspace to the workshop; from then on
    the workshop's copy is the one that changes. Events: `status`, `tool`
    (which tool on which file), `tool_error`, and finally `done` (the agent's
    reply, the files changed, the checkpoint) or `error`.

    A turn is paid agent work, so it is refused past a daily cap — before it
    starts, not part-way — and a user has one at a time (`_Edit`).
    """
    _check_money(user)
    run = _studio_ready(pid)
    return _begin_edit(pid, user).stream(run, body.message)


class ClientError(BaseModel):
    """A crash in the console, reported by the browser it happened in."""

    message: str = Field(max_length=500)
    stack: str = Field("", max_length=4000)
    url: str = Field("", max_length=500)


@v1.post("/client-errors", tags=["meta"], status_code=204,
         summary="Report a crash in the console (browser errors)")
def report_client_error(body: ClientError, user: auth.User = Depends(_guard)) -> Response:
    """Logged and alerted like a server error. Signed-in users only, and rate
    limited like any write, so it cannot be used to flood the log."""
    telemetry.log_client_error(body.message, stack=body.stack, url=body.url, user=user.sub)
    return Response(status_code=204)


class FollowupAnswer(BaseModel):
    """The owner's material, after the first version. Same shape as the
    material gate's answer: PUT files to …/assets/{id} first."""

    assets: dict[str, str] = {}     # asset_id -> upload | as_is | generate | wordmark | skip
    content: dict[str, str] = {}    # ask_id -> the owner's real answer ("" keeps it out)


@v1.get("/projects/{pid}/followups", tags=["studio"],
        summary="What the fast flow held back to ask once the first version exists")
def get_followups(pid: str) -> dict[str, Any]:
    """Each question carries `used` — what the first version did instead
    (generate, wordmark, skip, retracted) — so the interface can say so."""
    run = _run_for(pid)
    f = steps.load_followups(run)
    waiting = [] if f.get("answered") else f.get("options", [])
    # "First version: a generated image" over a flat grey placeholder was the
    # wrong answer to show, and picking "generate" again did nothing — it
    # matched what was supposedly used. Still a stand-in after the build means
    # the generation failed.
    failed = steps.pending_assets(run)
    waiting = [dict(o, used="failed") if o.get("asset_id") in failed and o.get("used") == "generate"
               else o for o in waiting]
    return {"waiting": bool(waiting), "options": waiting,
            "question": (f"{len(waiting)} thing(s) on this page only you can give us. "
                         "Each one shows what the first version used instead."
                         if waiting else "")}


@v1.post("/projects/{pid}/followups", tags=["studio"],
         summary="Apply the owner's material to the first version (SSE stream)")
def answer_followups(pid: str, body: FollowupAnswer,
                     user: auth.User = Depends(_guard)) -> StreamingResponse:
    """One studio turn carrying every answer at once, so the agent places the
    files and facts together and looks at the page once. Answering with what
    the first version already did (or `skip`) changes nothing and costs nothing."""
    from sparrow import agent_build

    _check_money(user)
    run = _studio_ready(pid)
    try:
        message, done = agent_build.followup_message(run, body.assets, body.content)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except WorkshopError as e:
        raise _relay(e)
    if not message:
        agent_build.mark_followups(run, done)
        def nothing():
            yield f"data: {json.dumps({'kind': 'done', 'reply': 'Nothing to change — the first version already does what you chose.', 'changed': []})}\n\n"
        return StreamingResponse(nothing(), media_type="text/event-stream")

    # Only when it is done: a failed turn leaves the questions open to answer again.
    return _begin_edit(pid, user).stream(
        run, message, on_done=lambda: agent_build.mark_followups(run, done))


def _possible_claims(pid: str) -> str:
    """What the agent-build verify set aside for the owner (`agent_build.AUTO_FIX`)."""
    try:
        rows = json.loads((PROJECTS / pid / "verify-findings.json").read_text())
    except (OSError, ValueError):
        return "- none recorded"
    rows = rows.get("for_owner", []) if isinstance(rows, dict) else []
    return "\n".join(f"- {r['where']}: {r['detail'].split('. If any', 1)[0]}"
                     for r in rows[:5]) or "- none"


@v1.get("/projects/{pid}/studio/suggestions", tags=["studio"],
        summary="Suggested next changes for this site, as chips")
def studio_suggestions(pid: str, user: auth.User = Depends(_guard)) -> dict:
    """Six requests the owner can tap, written for this site.

    Regenerated only when the site has changed since they were written —
    keyed on the latest studio checkpoint — so opening the studio twice does
    not cost two model calls. Past a spending cap the last ones are served, or
    none: nothing they suggest could be started anyway.
    """
    run = _studio_ready(pid)
    ws = _workshop()
    try:
        held = ws.info(pid)["exists"]
        history = ws.checkpoints(pid) if held else []
        export = PROJECTS / pid / "workspace" / "out"
        broken = ws.links(pid) if held else store.broken_links(export, f"/projects/{pid}/preview")
        pages = ws.pages(pid) if held else store.routes(export)
    except WorkshopError as e:
        raise _relay(e)
    after = history[0]["id"] if history else "generated"
    cache = PROJECTS / pid / "studio-suggestions.json"
    if cache.is_file():
        cached = json.loads(cache.read_text())
        # Written before "complete" existed: regenerate rather than serve less.
        if "complete" in cached and (cached.get("after") == after or _past_cap(user)):
            return cached
    if _past_cap(user):
        return {"after": after, "suggestions": [], "broken_links": len(broken), "complete": None}
    bb = Blackboard.model_validate_json(run.blackboard_path.read_text())
    content = steps.load_content(run)
    drafted = sum(1 for e in content.values() for v in (e.get("provenance") or {}).values()
                  if v != "user_supplied")
    confirmed = sum(1 for e in content.values() for v in (e.get("provenance") or {}).values()
                    if v == "user_supplied")
    facts = "\n".join([
        "Home page sections, top to bottom: "
        + ", ".join(s.id for s in sorted(bb.sections, key=lambda s: s.order)),
        "Images: " + ("; ".join(f"{a.id} ({a.provenance.value}, {a.kind.value})"
                                for a in bb.assets) or "none"),
        f"Copy: {confirmed} pieces confirmed by the owner, {drafted} drafted by the pipeline.",
        "Already changed in the studio: "
        + ("; ".join(c["message"] for c in history
                     if c["message"] != "Imported the generated site") or "nothing yet"),
        "Pages that exist: " + (", ".join(pages) or "/"),
        "Words on the page the owner never gave us — possibly invented names, numbers "
        "or facts, to check and remove if so:\n" + _possible_claims(pid),
        "Broken links on the site (text → href: problem):\n"
        + ("\n".join(f"- {b['text']} → {b['href']}: {b['problem']} (on {b['page']})"
                     for b in broken[:60]) or "- none"),
    ])
    from sparrow.agents.studio_guide import StudioGuide
    try:
        complete, rows = StudioGuide().suggest(bb, facts)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(502, f"could not write suggestions: {e}")
    out = {"after": after, "suggestions": rows, "broken_links": len(broken),
           "complete": {"label": "Complete the site", "prompt": complete} if complete else None}
    cache.write_text(json.dumps(out, indent=2))
    return out


@v1.get("/projects/{pid}/studio/checkpoints", tags=["studio"],
        summary="The edit history, newest first")
def studio_checkpoints(pid: str) -> list[dict]:
    _run_for(pid)
    try:
        return _workshop().checkpoints(pid)
    except WorkshopError as e:
        raise _relay(e)


class StudioRestore(BaseModel):
    """`previous` is undo: the checkpoint before the latest one."""

    checkpoint_id: str

    model_config = {"json_schema_extra": {"examples": [
        {"checkpoint_id": "previous"}, {"checkpoint_id": "3f2a9c1"}]}}


@v1.post("/projects/{pid}/studio/restores", tags=["studio"], status_code=201,
         summary="Go back to an earlier version (recorded as a new one)")
def studio_restore(pid: str, body: StudioRestore) -> dict:
    """Undo and restore were two verbs for one thing — the workshop's undo IS
    a restore of the checkpoint before the latest — so they are one resource.
    A restore never rewrites history: it records a new checkpoint, hence 201.
    `previous` keeps undo's own message ("Undid: …") and its "nothing to undo"
    refusal on a site with a single version."""
    _run_for(pid)
    try:
        done = (_workshop().undo(pid) if body.checkpoint_id == "previous"
                else _workshop().restore(pid, body.checkpoint_id))
    except WorkshopError as e:
        raise _relay(e)
    gateway.site_changed(pid)
    return done


@v1.get("/projects/{pid}/studio/pages", tags=["studio"],
        summary="The built site's pages, as URL paths under the preview")
def studio_pages(pid: str) -> list[str]:
    """Where the preview can go. From the workshop once the studio holds the
    site — it may have pages the generated export never had."""
    _run_for(pid)
    if _in_studio(pid):
        try:
            return _workshop().pages(pid)
        except WorkshopError as e:
            raise _relay(e)
    return store.routes(PROJECTS / pid / "workspace" / "out")


@v1.post("/activity", tags=["meta"], status_code=204,
         summary="Somebody is using the console (so the machine stays on)")
def somebody_is_here() -> Response:
    """Nothing to do: every write counts (`log_requests`), this one included."""
    return Response(status_code=204)


@app.get("/health", tags=["projects"], summary="Liveness")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/activity", include_in_schema=False)
def activity(request: Request) -> dict[str, Any]:
    """For `sleeper`, on this machine. The console does not forward it."""
    if (request.client.host if request.client else "") not in _LOOPBACK:
        raise HTTPException(404, "Not Found")
    # An open room is not saved yet, and nobody would be left to close it.
    return {"busy": any(not l.done for l in list(_LIVE.values())) or bool(_EDITS)
            or (rooms.on() and bool(rooms.everyone())),
            "idle_seconds": round(awake.idle_seconds())}


# Last, on purpose — see where `v1` is declared.
app.include_router(v1)
