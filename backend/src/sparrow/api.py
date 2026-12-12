"""HTTP surface for the harness.

Thin on purpose. Every endpoint either reads the blackboard or advances the run;
no logic lives here that is not about HTTP.

The shape follows from the three gates. A run is not a request/response — it takes
minutes and stops twice for a human — so the frontend starts it, streams progress,
and answers gates. Progress arrives over SSE because that is the smallest thing
that works in a browser without a socket.

    POST   /projects                      create from a brief + reference urls
    GET    /projects                      list
    GET    /projects/{id}                 blackboard + current stage
    POST   /projects/{id}/advance         run until the next gate (SSE stream)
    GET    /projects/{id}/gate            what is being asked, and the options
    POST   /projects/{id}/gate            answer it
    GET    /projects/{id}/directions      the design proposals at gate 2
    GET    /projects/{id}/assets          the per-image plan at the asset gate
    POST   /projects/{id}/assets/{aid}    upload the user's own image (multipart)
    GET    /projects/{id}/preview/*       the built site, served statically
    GET    /projects/{id}/shots/{name}    captures
    POST   /projects/{id}/studio/turns    edit the finished site (SSE stream)
    GET    /projects/{id}/studio/checkpoints   its edit history
    GET    /projects/{id}/studio/suggestions   what the owner might do next (chips)
    POST   /projects/{id}/studio/undo     undo the latest edit
    POST   /projects/{id}/studio/restore/{cid}  go back to any earlier version
    GET    /projects/{id}/studio/pages    the site's pages, for the preview
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import re
import threading
import time
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from pydantic import BaseModel
from dotenv import load_dotenv

from sparrow import gateway, telemetry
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

app = FastAPI(
    docs_url=None,
    redoc_url=None,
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
         "Drive the pipeline and answer gates. `/advance` streams SSE — use curl -N "
         "or EventSource, not the Try-it-out panel, which buffers."},
        {"name": "artifacts", "description": "The built site and its captures."},
    ],
)
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)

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

    def __init__(self, pid: str, run: Run) -> None:
        self.pid = pid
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
                           "cost": 0, "data": {}, "spent": round(self.run.spent, 4)})
            self._finish()
            return

    def _finish(self) -> None:
        with self.lock:
            if self.done:
                return
            self.done = True
            for q in self.subs:
                q.put(None)
        # Only if this is still the project's live run: a released, stalled
        # run that wakes later must not evict the fresh one that replaced it.
        if _LIVE.get(self.pid) is self:
            _LIVE.pop(self.pid, None)
            _ADVANCING.discard(self.pid)

    def _drive(self, run: Run) -> None:
        try:
            for ev in run.advance():
                self._publish({"stage": ev.stage.value, "kind": ev.kind,
                               "message": ev.message, "cost": ev.cost,
                               "data": ev.data, "spent": round(run.spent, 4)})
        except Exception as e:  # advance() catches stage errors; this is the rest
            self._publish({"stage": run.stage.value, "kind": "failed",
                           "message": f"{type(e).__name__}: {e}", "cost": 0,
                           "data": {}, "spent": round(run.spent, 4)})
        finally:
            self._finish()

    def _publish(self, payload: dict[str, Any]) -> None:
        with self.lock:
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


def _sse(live: _Live):
    """Replay, then tail. Blocking waits are bounded so a listener that went
    away is noticed at the next keepalive rather than never."""
    history, q = live.subscribe()
    try:
        for payload in history:
            yield f"data: {json.dumps(payload)}\n\n"
        if q is None:
            yield "event: end\ndata: {}\n\n"
            return
        while True:
            try:
                payload = q.get(timeout=15)
            except queue.Empty:
                yield ": keepalive\n\n"
                continue
            if payload is None:
                break
            yield f"data: {json.dumps(payload)}\n\n"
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
    project_id: str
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
    project = parts[1] if len(parts) > 1 and parts[0] == "projects" else None
    t0 = _t.perf_counter()
    with telemetry.trace(project or "_api"):
        try:
            response = await call_next(request)
        except Exception as e:
            telemetry.log_error(f"{request.method} {request.url.path}", e)
            raise
        telemetry.log_http(
            request.method, request.url.path, response.status_code,
            int((_t.perf_counter() - t0) * 1000),
            query=str(request.url.query) or None,
        )
        return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/docs", include_in_schema=False)
def swagger() -> Any:
    return get_swagger_ui_html(
        openapi_url="/openapi.json", title="sparrow — API",
        swagger_js_url="/static/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger-ui.css",
        swagger_favicon_url="/static/favicon.svg",
    )


@app.get("/redoc", include_in_schema=False)
def redoc() -> Any:
    return get_redoc_html(
        openapi_url="/openapi.json", title="sparrow — API",
        redoc_js_url="/static/redoc.standalone.js",
        redoc_favicon_url="/static/favicon.svg",
    )


@app.post("/suggest", tags=["elicitation"], summary="Autocomplete a half-typed prompt")
def suggest(body: SuggestRequest) -> dict[str, Any]:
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

    return Interviewer().suggest(body.q, body.limit)


@app.post("/interview", tags=["elicitation"], summary="Turn one sentence into a brief (does not create the project)")
def interview(body: InterviewRequest) -> dict[str, Any]:
    """One sentence in, a structured brief out — plus what had to be assumed.

    Deliberately does NOT create the project. The user sees the brief, corrects the
    assumptions, and only then commits: CLAUDE.md §2, nothing is generated until the
    brief exists and is right.
    """
    from sparrow.agents.interviewer import BriefDraft

    brief, constraints, assumed, confidence = BriefDraft().interview(body.prompt)
    return {
        "brief": brief.model_dump(mode="json"),
        "constraints": [c.text for c in constraints],
        "assumed": assumed,
        "confidence": confidence,
    }


@app.post("/projects", tags=["projects"], summary="Create a project from a brief and reference urls")
def create_project(body: CreateProject) -> dict[str, Any]:
    d = PROJECTS / body.project_id
    if (d / "blackboard.json").exists():
        raise HTTPException(409, "project already exists")
    d.mkdir(parents=True, exist_ok=True)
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
    return {"project_id": body.project_id, "stage": Stage.BRIEF.value}


@app.post("/projects/{pid}/rebind", tags=["artifacts"],
          summary="Re-bind a drifted export to the preview path and rebuild")
def rebind(pid: str) -> dict[str, Any]:
    """Repair a preview whose export was built for a different path.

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

    changed = steps.rebind_preview(run)
    built = False
    if changed["config"] or changed["sections"]:
        try:
            subprocess.run(["pnpm", "build"], cwd=run.workspace, check=True,
                           capture_output=True, timeout=900)
            built = True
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


@app.get("/projects", tags=["projects"], summary="List projects")
def list_projects() -> list[dict[str, Any]]:
    """One unreadable project must not take down the list.

    Blackboards written before a schema change do not validate against the current
    models — `Color.name` and the three font roles were both added mid-flight. A
    listing endpoint that 500s because one old record exists is worse than one that
    reports the record as unreadable.
    """
    out = []
    for f in PROJECTS.glob("*/blackboard.json"):
        d = f.parent
        # The DIRECTORY name, never bb.project_id. Every URL in this API is
        # keyed by the directory, and a project copied from another carries the
        # original's id inside its blackboard — `_assetgate-live` says
        # "crossborder-e2e" and the listing showed two rows with one id, either
        # of which navigated to the wrong project.
        row: dict[str, Any] = {
            "project_id": d.name,
            "updated_at": f.stat().st_mtime,
            # What the UI needs to decide whether a card is clickable at all.
            "has_preview": (d / "workspace/out/index.html").is_file(),
            # Present is not the same as usable: an export built for a different
            # path serves a page whose images all 404. False here means the UI
            # should offer POST /projects/{id}/rebind, not an iframe.
            "preview_bound": steps.preview_bound(_run_for(d.name))
            if (d / "workspace/out/index.html").is_file() else True,
            # Whether GET /projects/{id}/thumb can answer without launching a
            # browser. The console shows a card image either way; this only
            # tells it whether the first paint will be instant.
            "thumb_ready": (d / "shots/thumb.png").is_file(),
            # Whether a run is executing on this server right now. Without it
            # the console showed "Stopped at sources" over a run that was in
            # the middle of extracting sources.
            "running": d.name in _ADVANCING,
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
    # buries the one the user was just working on.
    out.sort(key=lambda r: r["updated_at"], reverse=True)
    return out


class BriefPatch(BaseModel):
    """A correction to the brief on a project that is already past gate 1."""

    product_name: str

    model_config = {"json_schema_extra": {"examples": [
        {"product_name": "voiceowl.ai"}]}}


@app.patch("/projects/{pid}/brief", tags=["projects"],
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
    /rebuild naming those assets — the response says which ones carry a brand.
    """
    run = _run_for(pid)
    if pid in _ADVANCING:
        raise HTTPException(409, "this project is advancing — wait for a gate")
    try:
        name = steps.record_product_name(run, body.product_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"project_id": pid, "product_name": name,
            "next": "imagery generated before this still shows the old name — "
                    "POST /projects/{pid}/rebuild with the assets that carry a brand"}


@app.get("/projects/{pid}", tags=["projects"], summary="Blackboard, stage, spend and recent log")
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
        "spent": round(run.spent, 4),
        "awaiting_gate": run.pending.gate.value if run.pending else None,
        # Handed to the studio: the workshop's copy is the live site, and the
        # pipeline no longer runs on this project.
        "in_studio": _in_studio(pid),
        "blackboard": bb.model_dump(mode="json"),
        "log": [{"stage": e.stage.value, "kind": e.kind, "message": e.message,
                 "cost": e.cost} for e in run.log[-60:]],
    }


@app.post("/projects/{pid}/advance", tags=["run"], summary="Run until the next gate (SSE stream)")
def advance(pid: str) -> StreamingResponse:
    """Run until the next gate. Server-sent events, one per stage transition.

    The run is driven on a server thread, so it keeps going if the client
    disconnects — closing a tab does not throw away work already paid for.
    Reconnect with this same call, or read-only with `GET /projects/{id}/events`,
    to get everything emitted so far and then the live tail.

    A second advance while one is in flight ATTACHES to it rather than starting
    another: there is one generator over the stages, so nothing is written or
    billed twice.
    """
    run = _run_for(pid)
    _not_in_studio(pid, advancing=True)
    # Already in flight: attach rather than refuse. There is still exactly one
    # generator over the stages — the second caller gets its history and then
    # its tail, and bills nothing. The 409 this used to raise is what left the
    # console unable to show a run it had not started.
    live = _LIVE.get(pid) or _Live(pid, run).start()
    return StreamingResponse(_sse(live), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.post("/projects/{pid}/stop", tags=["run"],
          summary="Stop the in-flight run, and any agent turn, now")
def stop(pid: str) -> dict[str, Any]:
    """Stop a running advance, studio turn or follow-up.

    The only way to stop a run used to be killing the server, and that left an
    orphaned worker serving stale state on the same port — which then ran a
    design stage nobody asked for. The run itself is cooperative: it stops at
    the next event it reports, so no stage is cut off halfway through a write,
    and the next /advance resumes from the same stage.

    The agent is not cooperative and does not need to be. Its turn runs in the
    workshop, on a thread built to outlive whoever was listening, so flagging
    the run alone left a build spending for minutes after "stopped" and holding
    the lock the resumed build then hit as 409. The workshop turn is cancelled
    outright and its edits rolled back.
    """
    live = _LIVE.get(pid)
    if live is not None:
        live.run.stop_requested = True
    agent = False
    try:
        agent = Workshop().cancel(pid)
    except (WorkshopError, OSError, httpx.HTTPError):
        pass                    # no workshop configured, or it is down: nothing to cancel
    if live is None and not agent:
        raise HTTPException(409, "nothing is running for this project")
    return {"project_id": pid, "stopping": True, "agent_stopped": agent,
            "note": ("the agent's turn was stopped and its edits discarded; "
                     if agent else "") + ("the run stops at its next event"
                                          if live is not None else "")}


@app.get("/projects/{pid}/events", tags=["run"],
         summary="Follow a run that is already advancing (SSE)")
def follow(pid: str) -> StreamingResponse:
    """Everything the in-flight run has emitted so far, then the live tail.

    Read-only: this never starts a run. If nothing is advancing it ends at
    once with `event: end`, and the caller should read GET /projects/{id} for
    where the project is parked instead. GET rather than POST so a plain
    EventSource can use it.
    """
    _run_for(pid)  # 404 on an unknown project
    live = _LIVE.get(pid)
    if live is None:
        def nothing():
            yield "event: end\ndata: {}\n\n"
        return StreamingResponse(nothing(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})
    return StreamingResponse(_sse(live), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/projects/{pid}/gate", tags=["run"], summary="What the run is waiting for, and the options")
def get_gate(pid: str) -> dict[str, Any]:
    run = _run_for(pid)
    if run.pending is None:
        return {"awaiting": False}
    r = run.pending
    return {"awaiting": True, "gate": r.gate.value, "question": r.question,
            "options": r.options, "artifacts": r.artifacts}


@app.post("/projects/{pid}/gate", tags=["run"], summary="Answer the open gate")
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
    # Where the next /advance picks up. Only the three stages that consume what
    # is ALREADY on the blackboard are allowed: `sources` re-fetches every
    # reference site and `design` re-proposes directions, which is a whole run's
    # cost and a gate the user already answered.
    stage: str = "build"

    model_config = {"json_schema_extra": {"examples": [
        {"sections": ["nav", "footer"], "stage": "build"},
        {"assets": ["hero-1"], "sections": ["hero"], "stage": "assets"}]}}


REBUILDABLE = {Stage.ASSETS, Stage.BUILD, Stage.VERIFY}


@app.post("/projects/{pid}/rebuild", tags=["run"],
          summary="Re-make named sections or assets, then advance from a later stage")
def rebuild(pid: str, body: Rebuild) -> dict[str, Any]:
    """The user-facing half of resume.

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
            "next": f"POST /projects/{pid}/advance"}


@app.get("/projects/{pid}/directions", tags=["run"], summary="The three design directions proposed at gate 2")
def directions(pid: str) -> list[dict[str, Any]]:
    p = PROJECTS / pid / "directions.json"
    if not p.exists():
        raise HTTPException(404, "no directions proposed yet")
    return json.loads(p.read_text())


@app.get("/projects/{pid}/assets", tags=["run"],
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


@app.post("/projects/{pid}/assets/{asset_id}", tags=["run"],
          summary="Upload the user's own image for one asset")
async def upload_asset(pid: str, asset_id: str,
                       file: UploadFile = File(...)) -> dict[str, Any]:
    """The user's real material, entering the run.

    Post the file FIRST, then answer the gate with `"upload"` for this asset —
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


@app.post("/projects/{pid}/owner-images", tags=["run"],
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


# HEAD as well as GET. A frontend checking "is there a preview here?" before
# rendering an iframe sends HEAD, and Starlette answers a GET-only route with
# 405 — which reads as "broken" rather than "not built yet". FastAPI derives the
# HEAD response from the GET handler, so the body is never sent.
@app.api_route("/projects/{pid}/preview/{path:path}", methods=["GET", "HEAD"],
               tags=["artifacts"],
               summary="The built site, static — drop in an iframe")
def preview(pid: str, path: str = "") -> Any:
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
        return _studio_preview(pid, path)
    base = (PROJECTS / pid / "workspace" / "out").resolve()
    target = (base / (path or "index.html")).resolve()
    if not str(target).startswith(str(base)):      # no traversal out of the export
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


@app.get("/projects/{pid}/files/{path:path}", tags=["artifacts"],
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


@app.get("/projects/{pid}/specimens/{name}", tags=["artifacts"],
         summary="A rendered design direction, or the source palettes")
def specimen(pid: str, name: str) -> FileResponse:
    base = (PROJECTS / pid / "specimens").resolve()
    target = (base / name).resolve()
    if not str(target).startswith(str(base)) or not target.exists():
        raise HTTPException(404, name)
    return FileResponse(target)


@app.get("/projects/{pid}/shots/{name:path}", tags=["artifacts"], summary="A capture")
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


@app.get("/projects/{pid}/thumb", tags=["artifacts"],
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
    cached = d / "shots" / "thumb.png"
    if cached.is_file():
        return FileResponse(cached, headers={"Cache-Control": "public, max-age=86400"})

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
    try:
        thumbnail(out, cached)
    except Exception as e:
        raise HTTPException(503, f"could not render a thumbnail: {e}") from e
    return FileResponse(cached, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/projects/{pid}/logs", tags=["artifacts"],
         summary="Replay a project's log — every request, stage and model call")
def logs(pid: str, kind: str | None = None, limit: int = 500) -> dict[str, Any]:
    kinds = {k.strip() for k in kind.split(",")} if kind else None
    return {"project_id": pid, "events": telemetry.read_run(pid, kinds, limit)}


@app.get("/projects/{pid}/logs/summary", tags=["artifacts"],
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


def _studio_preview(pid: str, path: str) -> Response:
    try:
        store.valid_pid(pid)
        r = _workshop().preview(pid, path)
    except (WorkshopError, store.StoreError) as e:
        raise HTTPException(502, f"studio preview unavailable: {e}")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"studio preview unavailable: {type(e).__name__}")
    if r.status_code >= 400:
        raise HTTPException(r.status_code, path)
    # No caching: the same URL changes with every studio edit.
    return Response(r.content, media_type=r.headers.get("content-type"),
                    headers={"Cache-Control": "no-store"})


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


@app.post("/projects/{pid}/studio/turns", tags=["studio"],
          summary="Ask the studio agent to change the finished site (SSE stream)")
def studio_turn(pid: str, body: StudioTurn) -> StreamingResponse:
    """One request from the user, e.g. "add a pricing page".

    The first call hands the generated workspace to the workshop; from then on
    the workshop's copy is the one that changes. Events: `status`, `tool`
    (which tool on which file), `tool_error`, and finally `done` (the agent's
    reply, the files changed, the checkpoint) or `error`.
    """
    run = _studio_ready(pid)
    ws = _workshop()
    try:
        _handover(pid, run, ws)
    except WorkshopError as e:
        raise _relay(e)
    token = gateway.TOKENS.issue(pid)
    try:
        events = ws.turn(pid, body.message, token)
        first = next(events)
    except WorkshopError as e:
        raise _relay(e)

    def sse():
        yield f"data: {json.dumps(first)}\n\n"
        try:
            for ev in events:
                yield f"data: {json.dumps(ev)}\n\n"
        except (WorkshopError, OSError) as e:
            yield f"data: {json.dumps({'kind': 'error', 'text': str(e)})}\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")


class FollowupAnswer(BaseModel):
    """The owner's material, after the first version. Same shape as the
    material gate's answer: post files to /assets/{id} first."""

    assets: dict[str, str] = {}     # asset_id -> upload | as_is | generate | wordmark | skip
    content: dict[str, str] = {}    # ask_id -> the owner's real answer ("" keeps it out)


@app.get("/projects/{pid}/followups", tags=["studio"],
         summary="What the fast flow held back to ask once the first version exists")
def get_followups(pid: str) -> dict[str, Any]:
    """Each question carries `used` — what the first version did instead
    (generate, wordmark, skip, retracted) — so the interface can say so."""
    f = steps.load_followups(_run_for(pid))
    waiting = [] if f.get("answered") else f.get("options", [])
    return {"waiting": bool(waiting), "options": waiting,
            "question": (f"{len(waiting)} thing(s) on this page only you can give us. "
                         "Each one shows what the first version used instead."
                         if waiting else "")}


@app.post("/projects/{pid}/followups", tags=["studio"],
          summary="Apply the owner's material to the first version (SSE stream)")
def answer_followups(pid: str, body: FollowupAnswer) -> StreamingResponse:
    """One studio turn carrying every answer at once, so the agent places the
    files and facts together and looks at the page once. Answering with what
    the first version already did (or `skip`) changes nothing and costs nothing."""
    from sparrow import agent_build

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

    ws = _workshop()
    try:
        _handover(pid, run, ws)
        events = ws.turn(pid, message, gateway.TOKENS.issue(pid))
        first = next(events)
    except WorkshopError as e:
        raise _relay(e)

    def sse():
        yield f"data: {json.dumps(first)}\n\n"
        ok = False
        try:
            for ev in events:
                ok = ok or (ev.get("kind") == "done" and not ev.get("reverted"))
                yield f"data: {json.dumps(ev)}\n\n"
        except (WorkshopError, OSError) as e:
            yield f"data: {json.dumps({'kind': 'error', 'text': str(e)})}\n\n"
        if ok:      # a failed turn leaves the questions open to answer again
            agent_build.mark_followups(run, done)

    return StreamingResponse(sse(), media_type="text/event-stream")


def _possible_claims(pid: str) -> str:
    """What the agent-build verify set aside for the owner (`agent_build.AUTO_FIX`)."""
    try:
        rows = json.loads((PROJECTS / pid / "verify-findings.json").read_text())
    except (OSError, ValueError):
        return "- none recorded"
    rows = rows.get("for_owner", []) if isinstance(rows, dict) else []
    return "\n".join(f"- {r['where']}: {r['detail'].split('. If any', 1)[0]}"
                     for r in rows[:5]) or "- none"


@app.get("/projects/{pid}/studio/suggestions", tags=["studio"],
         summary="Suggested next changes for this site, as chips")
def studio_suggestions(pid: str) -> dict:
    """Six requests the owner can tap, written for this site.

    Regenerated only when the site has changed since they were written —
    keyed on the latest studio checkpoint — so opening the studio twice does
    not cost two model calls.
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
        if cached.get("after") == after and "complete" in cached:
            return cached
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


@app.get("/projects/{pid}/studio/checkpoints", tags=["studio"],
         summary="The edit history, newest first")
def studio_checkpoints(pid: str) -> list[dict]:
    _run_for(pid)
    try:
        return _workshop().checkpoints(pid)
    except WorkshopError as e:
        raise _relay(e)


@app.post("/projects/{pid}/studio/undo", tags=["studio"], summary="Undo the latest edit")
def studio_undo(pid: str) -> dict:
    _run_for(pid)
    try:
        return _workshop().undo(pid)
    except WorkshopError as e:
        raise _relay(e)


@app.post("/projects/{pid}/studio/restore/{cid}", tags=["studio"],
          summary="Go back to an earlier version (recorded as a new one)")
def studio_restore(pid: str, cid: str) -> dict:
    _run_for(pid)
    try:
        return _workshop().restore(pid, cid)
    except WorkshopError as e:
        raise _relay(e)


@app.get("/projects/{pid}/studio/pages", tags=["studio"],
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


@app.get("/health", tags=["projects"], summary="Liveness")
def health() -> dict[str, str]:
    return {"status": "ok"}
