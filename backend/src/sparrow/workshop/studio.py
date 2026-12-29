"""Agent sessions and builds, both jailed.

One DeepSeek Harness runtime per project, started on the first turn and kept
warm until it idles out. Each request gets a new session that starts with a
short note of what happened before (see `history`), not the conversation
itself: resuming one session carried the whole build into every later call.

A turn streams small events — which tool ran on which file — and ends with the
agent's own summary, the files that changed, and a checkpoint id. Translating
those into words a business owner reads is the office's job, not this one: the
workshop reports facts.

The runtime is configured by a profile patch written here, not by the user:
it routes the model through the office's gateway and removes the tools a
website editor has no business holding — `plugin_manager` can install code
into the runtime itself, and the scheduler starts work nobody asked for.
"""

from __future__ import annotations

import json
import queue
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterator

from sparrow.workshop import files, look, resources, room, store
from sparrow.workshop.config import WorkshopConfig
from sparrow.workshop.jail import JailMounts, jail_argv, launcher_script

# The route and model names the agent asks the gateway for. Labels only: the
# gateway maps "studio" to whichever model the office is configured to use.
ROUTE = "office"
MODEL = "studio"
TOKEN_ENV = "STUDIO_LLM_TOKEN"
BUILD_TIMEOUT = 300

PATCH = """\
# Written by sparrow.workshop.studio — regenerated on every workshop start.
- id: llm-pi-ai
  config:
    providers:
      {route}:
        displayName: Studio
        api: openai-completions
        baseURL: {llm_url}
        apiKeyEnv: {token_env}
        models:
          - id: {model}
            name: Studio
            input: [text, image]
            contextWindow: 400000
            maxTokens: 64000
        # Most calls start answering inside 35 s (164 calls, 2026-12-10..13:
        # median 8 s, p95 33 s). But Azure's heaviest calls — planning after
        # the agent looks at the references, writing the whole page — started
        # answering at 122-126 s, just past the old 120 s limit: the agent threw
        # away an answer seconds from arriving and sent the same heavy call
        # again, five times in a row on one build (10.5 minutes lost). Those
        # calls carry pictures, so they cannot go to the text-only backup;
        # waiting is the fix. 240 s still ends a truly dead stream; the first
        # agent build lost ten minutes to the 300 s default on one of those.
        streamIdleTimeoutMs: 240000

# The workspace has no .git (checkpoints live outside it), so the project root
# is marked by package.json: AGENTS.md at the workspace root is always found.
- id: agent-instructions
  config:
    maxBytes: 65536
    projectRootMarkers: [package.json]

# generate_asset: images and video, made by the office through the gateway with
# the same project-bound token the model route uses. 10 minutes, because video is.
- insert:
    - id: studio-assets
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: studio
        transport: streamable-http
        url: {mcp_url}
        headers:
          Authorization: !!js '`Bearer ${{process.env.{token_env}}}`'
        toolCallTimeoutMs: 600000

- id: tool-plugin-manager
  disabled: true
- id: tool-schedule
  disabled: true
- id: schedule
  disabled: true
"""


def runtime_paths() -> tuple[Path, Path]:
    """(the runtime package directory, the runtime executable)."""
    from deepseek_harness_runtime import bundled_package_dir, bundled_runtime_path
    return Path(bundled_package_dir()), Path(bundled_runtime_path())


def write_patch(cfg: WorkshopConfig) -> Path:
    path = cfg.root / "_config" / "studio.patch.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(PATCH.format(route=ROUTE, llm_url=cfg.llm_url, mcp_url=cfg.assets_url,
                                 token_env=TOKEN_ENV, model=MODEL))
    return path


def mounts(cfg: WorkshopConfig, proj: store.Project, *readonly: Path) -> JailMounts:
    return JailMounts(workspace=proj.workspace, home=proj.home, node=cfg.node,
                      node_modules=cfg.deps / "node_modules", readonly=readonly)


# ── builds ──────────────────────────────────────────────────────────────────

def _deps(folder: Path) -> dict:
    d = json.loads(files.read_text(folder, "package.json"))
    return {**d.get("dependencies", {}), **d.get("devDependencies", {})}


def build(cfg: WorkshopConfig, proj: store.Project) -> dict:
    """`next build` in the jail. Returns {ok, seconds, log}.

    Refuses a workspace whose dependencies differ from the shared install:
    node_modules is the scaffold's, so a package the agent added would be
    missing at build time and fail confusingly three screens down the log.
    """
    try:
        ours = _deps(proj.workspace)
    except (OSError, ValueError) as e:
        return {"ok": False, "seconds": 0, "log": f"package.json cannot be read: {e}"}
    if ours != _deps(cfg.deps):
        return {"ok": False, "seconds": 0, "log":
                "package.json dependencies differ from the shared install; "
                "adding packages is not supported yet"}
    t0 = time.time()
    done = _next_build(cfg, proj)
    for _ in range(FONT_TRIES):
        if done["ok"] or not _FONT_LOST.search(done["log"]):
            break
        # A font that did not arrive once is remembered in .next as missing, and
        # every later build failed on it (measured on two of six sites).
        shutil.rmtree(proj.workspace / ".next", ignore_errors=True)
        done = _next_build(cfg, proj)
    return {**done, "seconds": round(time.time() - t0, 1)}


FONT_TRIES = 2
_FONT_LOST = re.compile(r"internal/font/google/font'|Failed to fetch `[^`]+` from Google Fonts")


def _next_build(cfg: WorkshopConfig, proj: store.Project) -> dict:
    argv = jail_argv(mounts(cfg, proj),
                     [str(proj.workspace / "node_modules" / ".bin" / "next"), "build"], {})
    t0 = time.time()
    try:
        r = subprocess.run(resources.limited(argv, proj.pid), capture_output=True, text=True,
                           timeout=BUILD_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"ok": False, "seconds": BUILD_TIMEOUT, "log": "build timed out"}
    log = (r.stdout + r.stderr)[-6000:]
    if r.returncode in (-9, 137) or (r.returncode and "SIGKILL" in log):
        log += (f"\nThe build was killed. It most likely used more than its {resources.MEMORY_MB} "
                "MB of memory: look for an endless loop or for data built without a limit.")
    return {"ok": r.returncode == 0, "seconds": round(time.time() - t0, 1), "log": log}


# ── agent sessions ──────────────────────────────────────────────────────────

REPAIR = """\
The production build failed after your change. Fix the cause — do not delete \
the feature or work around the error — then run ./node_modules/.bin/next build \
again until it passes. Reply with one plain sentence.

Build output (tail):
{log}
"""

LOOKS_RIGHT = "LOOKS RIGHT"
LOOK = """\
Your change builds. These are screenshots of the built pages you affected \
({pages}), at desktop width, top to bottom. Check them as the owner will see \
them: text that is invisible or unreadable against its background, overlapping \
or clipped elements, missing or broken images, layout that does not match the \
rest of the site, anything that does not do what was asked. If something is \
wrong, fix it and rebuild, then reply with one plain sentence about what you \
polished. If everything is right, change nothing and reply exactly: LOOKS RIGHT
"""


# ── what happened before ────────────────────────────────────────────────────

HISTORY = """\
Each request in this studio starts a new conversation. What happened before, \
oldest first, so "it", "again" and "that section" mean what the owner means. \
The files are the truth — read what you change before changing it.

{turns}{checkpoints}
The owner's request:
"""
TURNS_KEPT = 6


def remember(proj: store.Project, message: str, end: dict) -> None:
    """One line per finished turn, outside the workspace (the agent cannot edit it)."""
    if end.get("kind") != "done":
        return
    row = {"at": int(time.time()), "request": message.strip()[:300],
           "reply": str(end.get("reply") or "").strip()[:400],
           "changed": list(end.get("changed") or [])[:12],
           "reverted": bool(end.get("reverted"))}
    with proj.turns.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def _recent(proj: store.Project) -> list[dict]:
    try:
        lines = proj.turns.read_text(encoding="utf-8").splitlines()[-TURNS_KEPT:]
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def history(proj: store.Project) -> str:
    """The note an owner's turn starts with; "" before the first turn.

    The checkpoint list is there because the owner can undo outside any turn:
    a reply that says "added a pricing page" may describe a page since removed.
    """
    rows = _recent(proj)
    try:
        cps = store.since_import(proj)
    except Exception:
        cps = []
    if not rows and not cps:
        return ""              # the build's own first turn: nothing came before
    lines = []
    for r in rows:
        first = r.get("request", "").splitlines()[0] if r.get("request") else ""
        if r.get("reverted"):
            what = "it broke the build and was undone"
        elif r.get("changed"):
            what = "changed " + ", ".join(r["changed"])
        else:
            what = "nothing changed"
        reply = " ".join(str(r.get("reply", "")).split())
        lines.append(f'- "{first[:200]}" → {what}.' + (f' You replied: "{reply}"' if reply else ""))
    tail = ("\n\nSite history, newest last: " + " · ".join(c[:100] for c in cps) + "\n"
            if cps else "\n")
    return HISTORY.format(turns="\n".join(lines) or "(no notes kept yet)", checkpoints=tail)


class Busy(RuntimeError):
    pass


class Cancelled(RuntimeError):
    """The owner stopped the turn; see `Studio.cancel`."""


class ModelUnavailable(RuntimeError):
    pass


@dataclass
class _Live:
    harness: object
    session: object     # this turn's; set by `turn`, None between turns
    token: str
    last_used: float = field(default_factory=time.time)


# Tools that are the agent's own bookkeeping rather than work on the site: their
# effect is reported through other events (todo/write) or not at all.
_QUIET_TOOLS = {"todo_write", "create_goal", "get_goal", "update_goal", "working_directory"}
_LINE = re.compile(r"^\s*\d+: ", re.M)


class Translator:
    """Runtime notifications → the workshop's activity events, for one agent run.

    The owner's UI shows the agent working the way a coding agent's terminal
    does — each tool on what it touched, the result underneath, the to-do list
    as it changes — so these events carry that, and nothing more:

        tool         {id, tool, target, detail}     a call started
        tool_result  {id, ok, summary}              how it ended, one or a few lines
        todos        {items: [{content, status}]}   the agent's plan, whole, each time
        note         {text}                         words the agent wrote beside its tools

    Every absolute path is cut back to workspace-relative before it leaves:
    the jail's layout is the workshop's business, not the browser's.
    Results do not name their tool, so calls are remembered by id.
    """

    def __init__(self, workspace: Path) -> None:
        self.ws = str(workspace)
        self.calls: dict[str, str] = {}

    def _rel(self, text: str) -> str:
        text = text.replace(self.ws + "/", "")
        return text.replace(self.ws, ".")

    def _call(self, data: dict) -> dict | None:
        name, cid = data.get("name") or "", data.get("callId") or ""
        self.calls[cid] = name
        if name in _QUIET_TOOLS:
            return None
        raw = data.get("arguments")
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except json.JSONDecodeError:
            args = {}
        target, detail = "", ""
        for key in ("file_path", "path", "pattern"):
            if isinstance(args.get(key), str) and args[key]:
                target = self._rel(args[key])
                break
        if name.endswith("generate_asset"):
            target = str(args.get("filename", ""))
            detail = f"{args.get('kind', '')} · {args.get('shape', '')}"
        elif name == "bash":
            target = self._rel(str(args.get("command", "")))[:240]
            detail = str(args.get("description", ""))[:160]
        elif name == "edit":
            old = str(args.get("old_string", "")).count("\n") + 1
            new = str(args.get("new_string", "")).count("\n") + 1
            detail = f"+{new} −{old}"
        elif name == "write":
            detail = f"{str(args.get('content', '')).count(chr(10)) + 1} lines"
        elif name == "grep" and args.get("path"):
            detail = f"in {self._rel(str(args['path']))}"
        return {"kind": "tool", "id": cid, "tool": name, "target": target[:240], "detail": detail}

    def _result(self, data: dict) -> dict | None:
        msg = data.get("message") or data
        cid = msg.get("toolCallId") or (msg.get("source") or {}).get("callId") or ""
        name = self.calls.get(cid, "")
        if name in _QUIET_TOOLS:
            return None
        text = "\n".join(b.get("text", "") for b in msg.get("content") or []
                         if b.get("type") == "text")
        text = self._rel(text).strip()
        ok = not msg.get("isError")
        if not ok:
            summary = text.splitlines()[0][:240] if text else "failed"
        elif name == "read":
            n = len(_LINE.findall(text))
            summary = f"{n} lines" if n else "read"
        elif name in ("glob", "grep"):
            rows = [r for r in text.splitlines() if r.strip()]
            summary = f"{len(rows)} {'files' if name == 'glob' else 'matches'}"
        elif name == "bash":
            tail = [r for r in text.splitlines() if r.strip()][-6:]
            summary = "\n".join(tail)[-600:] or "(no output)"
        elif name in ("edit", "write"):
            summary = "applied"
        else:
            summary = text.splitlines()[0][:200] if text else "done"
        return {"kind": "tool_result", "id": cid, "ok": ok, "summary": summary}

    def __call__(self, payload: dict) -> dict | None:
        ev = payload.get("event") or {}
        data = ev.get("data") or {}
        kind = ev.get("type")
        if kind == "tool/call":
            return self._call(data)
        if kind == "tool/result":
            return self._result(data)
        if kind == "todo/write":
            items = [{"content": str(t.get("content", ""))[:200], "status": t.get("status", "pending")}
                     for t in data.get("todos") or []]
            return {"kind": "todos", "items": items}
        if kind == "assistant/message":
            blocks = (data.get("message") or {}).get("content") or []
            # Text beside a tool call is narration; text alone is the final
            # answer, which arrives as the turn's reply instead.
            if any(b.get("type") == "tool-call" for b in blocks):
                text = " ".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
                if text:
                    return {"kind": "note", "text": self._rel(text)[:800]}
        return None


class _Skip(Exception):
    pass


class Studio:
    # Held while a runtime is ended. In a room that kills every process the site
    # has, and a stopped turn used to begin undoing itself meanwhile: its git was
    # killed too, and left half an edit and a lock (Lanternfall, 2026-12-28). The
    # turn closes the runtime as well before it undoes anything, so it waits here.
    _closing = threading.RLock()

    def __init__(self, cfg: WorkshopConfig) -> None:
        self.cfg = cfg
        self.patch = write_patch(cfg)
        self.runtime_dir, self.runtime = runtime_paths()
        self._live: dict[str, _Live] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._cancelled: set[str] = set()
        self._full: set[str] = set()       # stopped for going past their disk limit
        # Every runtime is started from this one thread, which lives as long as
        # the workshop. The jail runs with --die-with-parent, and Linux ties
        # that to the THREAD that spawned the process, not the process: started
        # from a turn's worker thread, the runtime was SIGKILLed the moment that
        # turn ended, and the owner's next request hit a dead pipe (exit -9).
        self._spawner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dsh-spawn")
        threading.Thread(target=self._reap, daemon=True).start()
        resources.watch(self._folders, self._disk_full)

    def _folders(self, pid: str) -> list[Path]:
        """What the jail can write. Not the history, which it cannot."""
        if pid in self._full:
            return []
        proj = store.project(self.cfg.root, pid)
        return [proj.workspace, proj.home]

    def _disk_full(self, pid: str) -> None:
        """Kill what is running. A turn then undoes itself, on its own thread;
        with none running, only the space is taken back."""
        turn = self.busy(pid)
        if turn:
            # Marked before the kill: the turn sees its runtime die, and must
            # already know why. `_full` also keeps the watch off the undoing.
            self._full.add(pid)
            self._cancelled.add(pid)
        with self._closing:
            resources.stop(pid)
            self._close(pid)
        if turn:
            return
        store.sweep(store.project(self.cfg.root, pid))

    def _lock(self, pid: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(pid, threading.Lock())

    def _launch(self, proj: store.Project, token: str) -> _Live:
        from deepseek_harness import DeepSeekHarness

        m = mounts(self.cfg, proj, self.runtime_dir, self.patch.parent)
        # The runtime re-renders cordis.yml on every boot, but the two files it
        # renders FROM — the persistent user patch and the plugin manifest — it
        # only writes on first boot. Read-only after that, so nothing in the
        # jail can re-enable the plugin installer or add a plugin for next time.
        # Real files only: bwrap follows a link, on the host, so a link here
        # would bind whatever file it names into the jail.
        locked = tuple(proj.home / f for f in ("profiles/sdk/cordis.patch.yml",
                                               "profiles/sdk/package.json")
                       if files.is_file(proj.home, f))
        # The dossier is the office's description of the site; the agent reads
        # it and must not be able to rewrite what it is told.
        if files.is_file(proj.workspace, proj.dossier.name):
            locked += (proj.dossier,)
        if locked:
            m = replace(m, readonly_over=locked)
        proj.launcher.write_text(launcher_script(m, self.runtime, (TOKEN_ENV,),
                                                 resources.limited_shell(proj.pid)))
        proj.launcher.chmod(0o700)
        h = DeepSeekHarness(
            dsh_home=str(proj.home), cwd=str(proj.workspace), dsh_bin=str(proj.launcher),
            provider=ROUTE, model=MODEL, patches=(str(self.patch),),
            env={TOKEN_ENV: token}, initialize_timeout_seconds=120)
        self._spawner.submit(h.start).result()
        return _Live(h, None, token)

    @staticmethod
    def _alive(live: _Live) -> bool:
        proc = getattr(live.harness.client, "_proc", None)
        return proc is not None and proc.poll() is None

    def _close(self, pid: str) -> None:
        with self._closing:
            live = self._live.pop(pid, None)
            if live is not None:
                try:
                    live.harness.close()
                except Exception:
                    pass
                if room.name():
                    resources.stop(pid)     # no jail to take its children with it

    def _reap(self) -> None:
        while True:
            time.sleep(60)
            for pid, live in list(self._live.items()):
                lock = self._lock(pid)
                if time.time() - live.last_used > self.cfg.idle_seconds and lock.acquire(False):
                    try:
                        self._close(pid)
                    finally:
                        lock.release()

    def busy(self, pid: str) -> bool:
        return self._lock(pid).locked()

    def forget(self, pid: str) -> None:
        """Close an idle runtime whose workspace is about to be replaced.

        The jail binds the workspace DIRECTORY, and an import deletes and
        recreates it. Measured on the voiceowl resume of 2026-12-10: the warm
        runtime from the failed attempt kept the deleted directory, so the next
        turn read "src/app/page.tsx: not found" and every shell call was refused
        for want of a working directory — a build running blind on a stale mount.
        """
        self._close(pid)

    def cancel(self, pid: str) -> bool:
        """Stop the running turn now, and keep nothing it did.

        A turn runs on its own thread and was built to outlive its caller, so
        the office's /stop ended the stream and the agent went on spending:
        measured on Core by Clare Smyth, a stopped build ran on for minutes
        and held the lock, and the resumed build hit 409 until the workshop
        was restarted. Closing the runtime makes the session's call raise; the
        turn's thread sees the mark and rolls the workspace back to where the
        turn began. A model call already on the wire is lost, not finished.
        """
        if not self.busy(pid):
            return False
        self._cancelled.add(pid)
        self._close(pid)
        return True

    def _run(self, live: _Live, proj: store.Project, prompt, emit) -> str:
        translate = Translator(proj.workspace)

        def on_n(n) -> None:
            e = translate(n.payload)
            if e is not None:
                emit(e)

        r = live.session.run(prompt, on_notification=on_n)
        live.last_used = time.time()
        # A model that never answered (rate-limited, gateway down) ends the turn
        # with finish_reason "error" and no text. Reported as "done, nothing
        # changed" that looked to the owner like the request was ignored.
        if r.finish_reason == "error" and not (r.final_response or "").strip():
            raise ModelUnavailable("the model did not answer — it may be rate-limited; "
                                   "try again in a few minutes")
        return r.final_response or ""

    def _settle(self, live: _Live, proj: store.Project, emit, repairs: int) -> dict:
        """Build; on failure hand the log back to the agent, up to `repairs` times."""
        emit({"kind": "status", "text": "checking the build"})
        result = build(self.cfg, proj)
        for _ in range(repairs):
            if result["ok"]:
                break
            emit({"kind": "status", "text": "fixing a build error"})
            self._run(live, proj, REPAIR.format(log=result["log"][-3500:]), emit)
            emit({"kind": "status", "text": "checking the build"})
            result = build(self.cfg, proj)
        return result

    def _loop(self, live: _Live, proj: store.Project, message: str, emit,
              look_after: bool = True, look_only: bool = False, context: str = "") -> dict:
        """edit → build (→ repair) → look (→ polish → build) → one checkpoint.

        Whatever the user is shown has built. A change that never builds is
        thrown away without a trace — it was never on the page, so there is
        nothing to undo — and the user is told that plainly.

        `look_only` skips the edit: the files changed outside the agent (real
        images over the placeholders it built with), so the site is built and
        the agent looks, with `message` saying what changed.

        `context` goes before the message the agent reads (what happened in
        earlier turns), never into the checkpoint's title.
        """
        t0 = time.time()
        base = store.head(proj)
        reply = "" if look_only else self._run(live, proj, context + message, emit)
        if not look_only and not store.files_since(proj, base):
            return {"kind": "done", "reply": reply, "changed": [], "checkpoint": None,
                    "reverted": False, "seconds": round(time.time() - t0, 1)}

        built = self._settle(live, proj, emit, repairs=2)
        if not built["ok"]:
            emit({"kind": "status", "text": "undoing a change that broke the site"})
            store.reset_to(proj, base)
            build(self.cfg, proj)  # put the preview back to the last good site
            return {"kind": "done", "reply": reply, "changed": [], "checkpoint": None,
                    "reverted": True, "build_log": built["log"][-1500:],
                    "seconds": round(time.time() - t0, 1)}
        good = store.checkpoint(proj, "studio: built") or base

        # A guardrail fix ("remove this name", "place that image") is checked
        # by the guardrails again, not by eye: the look-and-polish pass doubled
        # the cost of each fix round and changed nothing the checks asked for.
        shots: list[dict] = []
        try:
            if not look_after:
                raise _Skip

            emit({"kind": "status", "text": "looking at the result"})
            shots = look.shoot(proj.export, look.base_path(proj.workspace),
                               ["/"] if look_only else
                               look.routes_for(store.files_since(proj, base)))
        except _Skip:
            pass
        except Exception as e:  # a missing browser must not cost the user their change
            emit({"kind": "status", "text": f"could not take screenshots ({type(e).__name__})"})
            shots = []
        if shots:
            blocks: list[dict] = [{"type": "text", "text": LOOK.format(
                pages=", ".join(sorted({s["route"] for s in shots})))}]
            if look_only:
                blocks.insert(0, {"type": "text", "text": context + message})
            for s in shots:
                blocks.append({"type": "text", "text": f"{s['route']} — part {s['part']} of {s['of']}"})
                blocks.append({"type": "image", "data": s["data"], "mimeType": "image/jpeg"})
            note = self._run(live, proj, blocks, emit)
            if store.files_since(proj, good):
                emit({"kind": "status", "text": "polishing"})
                polished = self._settle(live, proj, emit, repairs=1)
                if polished["ok"]:
                    if note.strip() and LOOKS_RIGHT not in note:
                        reply = f"{reply}\n\n{note}".strip()
                else:
                    store.reset_to(proj, good)
                    build(self.cfg, proj)

        changed = store.files_since(proj, base)
        title = message.strip().splitlines()[0][:120] or "Studio change"
        cid = store.squash_since(proj, base, title)
        return {"kind": "done", "reply": reply, "changed": changed, "checkpoint": cid,
                "reverted": False, "screenshots": len(shots),
                "seconds": round(time.time() - t0, 1)}

    def restore(self, proj: store.Project, cid: str | None = None) -> str | None:
        """Go back to checkpoint `cid`, or to the one before the latest, and build it.

        The history does not hold the built pages. Without the build the files
        went back and the preview, and the kept copy, still showed the undone
        change (Lanternfall, 2026-12-29). A version that does not build is not
        gone back to: the site stays as it was.
        """
        lock = self._lock(proj.pid)
        if not lock.acquire(False):
            raise Busy(proj.pid)
        try:
            self._cancelled.discard(proj.pid)
            base = store.head(proj)
            done = (store.undo(proj) if cid is None
                    else store.restore(proj, cid, f"Restored {cid}"))
            if build(self.cfg, proj)["ok"]:
                return done
            store.drop_since(proj, base)
            if proj.pid in self._full:
                store.sweep(proj)
            build(self.cfg, proj)
            raise store.StoreError("that version could not be built, so your site was left as it was")
        finally:
            self._cancelled.discard(proj.pid)
            self._full.discard(proj.pid)
            lock.release()

    def turn(self, proj: store.Project, message: str, token: str,
             look_after: bool = True, fresh: bool = False,
             look_only: bool = False) -> Iterator[dict]:
        """Run one user request. Yields events; the last is `done` or `error`.

        The turn runs on its own thread and finishes even if the caller stops
        listening — the work is paid for, and the checkpoint at the end is what
        makes it undoable.
        """
        lock = self._lock(proj.pid)
        if not lock.acquire(False):
            raise Busy(proj.pid)
        # Cleared here, under the lock and before the thread exists: `cancel`
        # only acts on a held lock, so a stop that lands while the thread is
        # still starting is kept, not wiped by the thread's first line.
        self._cancelled.discard(proj.pid)
        base = store.head(proj)
        q: queue.Queue = queue.Queue()

        def work() -> None:
            try:
                live = self._live.get(proj.pid)
                if live is not None and (live.token != token or not self._alive(live)):
                    # A new token means a fresh runtime; so does one that died
                    # between turns — relaunched and resumed, never surfaced.
                    self._close(proj.pid)
                    live = None
                if live is None:
                    q.put({"kind": "status", "text": "starting"})
                    live = self._live[proj.pid] = self._launch(proj, token)
                # Every turn in a new session. The agent reads AGENTS.md and
                # the files it needs instead of resending earlier turns with
                # every call: no prompt caching upstream, so a resumed session
                # is paid for in full each call — the homestay's turns sent
                # 90k-123k tokens a call, most of it the original build.
                # A self-contained task (a guardrail fix list) gets no history;
                # an owner's request gets the short note of earlier turns.
                live = replace(live, session=live.harness.start_session(
                    f"{'task' if fresh else 'turn'}-{int(time.time() * 1000)}"))
                context = "" if fresh else history(proj)
                end = self._loop(live, proj, message, q.put, look_after, look_only, context)
                if proj.pid in self._cancelled:
                    raise Cancelled(proj.pid)
                remember(proj, message, end)
                q.put(end)
            except Exception as e:
                if isinstance(e, Cancelled) or proj.pid in self._cancelled:
                    # Whatever the runtime's death raised, it was asked for.
                    self._close(proj.pid)
                    full = proj.pid in self._full
                    store.reset_to(proj, base)
                    if full:
                        store.sweep(proj)
                    build(self.cfg, proj)   # the preview back to the last good site
                    q.put({"kind": "error", "text":
                           "this change filled the site's disk space, so it was stopped and "
                           "undone. Your site is as it was"} if full else
                          {"kind": "error", "stopped": True,
                           "text": "Nothing from this change was kept."})
                elif isinstance(e, ModelUnavailable):
                    # The runtime is fine; only the model was not reachable. Keep it warm.
                    q.put({"kind": "error", "text": str(e)})
                else:  # the runtime died or the gateway refused
                    self._close(proj.pid)
                    q.put({"kind": "error", "text": f"{type(e).__name__}: {e}"[:800]})
            finally:
                self._cancelled.discard(proj.pid)
                self._full.discard(proj.pid)
                if (kept := self._live.get(proj.pid)) is not None:
                    kept.last_used = time.time()   # the turn ran on a copy
                lock.release()
                q.put(None)

        threading.Thread(target=work, daemon=True).start()
        while (e := q.get()) is not None:
            yield e
