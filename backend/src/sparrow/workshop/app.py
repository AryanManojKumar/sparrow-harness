"""The workshop's HTTP surface. Only the office calls it.

    GET    /health                              liveness (no auth)
    GET    /projects/{pid}                      does the workshop hold it, is it busy
    PUT    /projects/{pid}/workspace            import a workspace (tar.gz body)
    GET    /projects/{pid}/workspace            export it back (tar.gz)
    PUT    /projects/{pid}/dossier              AGENTS.md: what the agent knows about the site
    PUT    /projects/{pid}/assets/{name}        save a generated image or video into public/assets
    POST   /projects/{pid}/build                next build, jailed
    POST   /projects/{pid}/turns                one studio request (SSE stream)
    GET    /projects/{pid}/turns/{turn}         the same stream again, after event N
    GET    /projects/{pid}/pages                the built site's pages
    GET    /projects/{pid}/links                links on the built site that go nowhere
    GET    /projects/{pid}/shots?route=/        screenshots of a built page (base64 JPEG tiles)
    GET    /projects/{pid}/still                the home page's first screen, one small JPEG
    GET    /projects/{pid}/checkpoints          history, newest first
    POST   /projects/{pid}/undo                 restore the previous checkpoint
    POST   /projects/{pid}/restore/{cid}        restore a named checkpoint
    GET    /projects/{pid}/preview/{path}       the built export
    GET    /projects/{pid}/saved                the whole project in one file (rooms)
    PUT    /projects/{pid}/saved                put it back
    POST   /projects/{pid}/visit                open a reference site, or draw pages (rooms)

Every route but /health needs `Authorization: Bearer $WORKSHOP_TOKEN`. In
production the host firewall also admits only the office; the token is what
still holds if that rule is ever wrong.

Run it with:  uv run --extra workshop uvicorn --factory sparrow.workshop.app:create_app --port 8100
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

from sparrow.workshop import files, resources, room, store
from sparrow.workshop.config import WorkshopConfig


# Azure's front end cuts a connection that says nothing for four minutes, and
# tells neither end. A model call that long is ordinary: the first full build on
# Azure (2026-12-28) finished in its room while the office waited for ever.
BEAT = 15.0


class _Feed:
    """One turn's events, kept until the project's next turn, so that a listener
    who was cut off can come back for what it missed."""

    def __init__(self, turn: str, events: Iterator[dict]) -> None:
        self.turn = turn
        self._said: list[str] = []
        self._over = False
        self._new = threading.Condition()
        threading.Thread(target=self._listen, args=(events,), daemon=True).start()

    def _listen(self, events: Iterator[dict]) -> None:
        ended = False
        try:
            for e in events:
                ended = ended or e.get("kind") in ("done", "error")
                self._say(e)
            if not ended:               # else the office would keep asking for the end
                self._say({"kind": "error", "text": "the workspace stopped before the "
                                                    "change was finished"})
        except Exception as e:  # noqa: BLE001 — told to whoever listens
            self._say({"kind": "error", "text": f"{type(e).__name__}: {e}"[:800]})
        finally:
            with self._new:
                self._over = True
                self._new.notify_all()

    def _say(self, e: dict) -> None:
        with self._new:
            self._said.append(json.dumps(e))
            self._new.notify_all()

    def follow(self, after: int = 0) -> Iterator[str]:
        n = max(0, after)
        while True:
            with self._new:
                if len(self._said) <= n and not self._over:
                    self._new.wait(BEAT)
                fresh, over = self._said[n:], self._over
            for said in fresh:
                n += 1
                yield f"id: {n}\ndata: {said}\n\n"
            if over:
                return
            if not fresh:
                yield ": still here\n\n"


class TurnBody(BaseModel):
    message: str
    turn: str = ""             # the caller's name for it, to come back to
    llm_token: str
    look: bool = True          # screenshot and polish after the change
    fresh: bool = False        # run in a new session, not the studio conversation
    look_only: bool = False    # no edit first: build, then look and polish


class VisitBody(BaseModel):
    """A site to read, or pages to draw (name: HTML)."""
    url: str = ""
    shots: bool = True
    html: dict[str, str] = {}
    width: int = 900


class _BuiltFile(FileResponse):
    """A file of the built site, sent from the descriptor that was checked.
    By path it would be opened a second time, and could be a link by then."""

    def __init__(self, root: Path, rel: str) -> None:
        self._file, name = files.open_page(root, rel)
        fd = self._file.fileno()
        super().__init__(f"/proc/self/fd/{fd}" if sys.platform == "linux" else root / name,
                         stat_result=os.fstat(fd),
                         media_type=mimetypes.guess_type(name)[0] or "application/octet-stream")

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._file.close()


def create_app(cfg: WorkshopConfig | None = None, studio: Any = None) -> FastAPI:
    cfg = cfg or WorkshopConfig.load()
    cfg.root.mkdir(parents=True, exist_ok=True)
    if cfg.room:
        room.refuse_if_unsafe()
        threading.Thread(target=room.prepare_libraries, args=(cfg.root,), daemon=True).start()
    if cfg.require_isolation:
        # Before the first request: a workshop whose jails can reach the cloud
        # metadata service or the office's private ports must not run at all.
        from sparrow.workshop import isolation
        for f in isolation.enforce(cfg):
            print(f"workshop isolation: {f.line()}", flush=True)
    print(f"workshop limits: {resources.enforce(cfg.require_isolation)}", flush=True)
    if studio is None:
        from sparrow.workshop.studio import Studio
        studio = Studio(cfg)
    from sparrow.workshop import studio as studio_mod

    app = FastAPI(title="sparrow workshop", docs_url=None, redoc_url=None)

    def auth(request: Request) -> None:
        got = request.headers.get("authorization", "")
        if not hmac.compare_digest(got.encode(), f"Bearer {cfg.token}".encode()):
            raise HTTPException(401, "unauthorized")

    def proj(pid: str) -> store.Project:
        if cfg.room and pid != cfg.room:
            raise HTTPException(404, "this room is another project's")
        try:
            return store.project(cfg.root, pid)
        except store.StoreError as e:
            raise HTTPException(400, str(e))

    def held(pid: str) -> store.Project:
        p = proj(pid)
        if not p.exists():
            raise HTTPException(404, "workshop does not hold this project")
        return p

    guarded = [Depends(auth)]
    feeds: dict[str, _Feed] = {}        # each project's latest turn

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.get("/projects/{pid}", dependencies=guarded)
    def info(pid: str) -> dict:
        p = proj(pid)
        return {"exists": p.exists(), "busy": studio.busy(pid) or room.visiting(),
                "has_preview": files.is_file(p.workspace, "out/index.html")}

    @app.put("/projects/{pid}/workspace", dependencies=guarded)
    async def put_workspace(pid: str, request: Request) -> dict:
        p = proj(pid)
        if studio.busy(pid):
            raise HTTPException(409, "a studio turn is running")
        body = await request.body()
        studio.forget(pid)          # a warm runtime would keep the old directory
        try:
            # On a thread: copying the libraries takes seconds, and /health must answer.
            await run_in_threadpool(store.import_workspace, p, body)
        except store.StoreError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "checkpoints": store.checkpoints(p, limit=1)}

    @app.get("/projects/{pid}/workspace", dependencies=guarded)
    def get_workspace(pid: str) -> Response:
        try:
            return Response(store.pack(held(pid).workspace), media_type="application/gzip")
        except store.StoreError as e:
            raise HTTPException(413, str(e))

    @app.get("/projects/{pid}/saved", dependencies=guarded)
    def get_saved(pid: str) -> StreamingResponse:
        p = held(pid)
        if studio.busy(pid):
            raise HTTPException(409, "a studio turn is running")
        f = tempfile.TemporaryFile(dir=cfg.root)
        try:
            store.save_to(p, f)
        except store.StoreError as e:
            f.close()
            raise HTTPException(413, str(e))
        return _sent(f, "application/gzip")

    def _sent(f: BinaryIO, kind: str) -> StreamingResponse:
        size = f.seek(0, os.SEEK_END)
        f.seek(0)

        def parts() -> Iterator[bytes]:
            with f:
                while piece := f.read(1 << 20):
                    yield piece

        return StreamingResponse(parts(), media_type=kind, headers={"Content-Length": str(size)})

    @app.post("/projects/{pid}/visit", dependencies=guarded)
    def visit(pid: str, body: VisitBody) -> StreamingResponse:
        proj(pid)                   # its site need not be here yet
        try:
            return _sent(room.visit(cfg.root, body.model_dump()), "application/x-tar")
        except RuntimeError as e:
            raise HTTPException(502, str(e))

    @app.put("/projects/{pid}/saved", dependencies=guarded)
    async def put_saved(pid: str, request: Request) -> dict:
        p = proj(pid)
        if studio.busy(pid):
            raise HTTPException(409, "a studio turn is running")
        with tempfile.TemporaryFile(dir=cfg.root) as f:
            size = 0
            async for piece in request.stream():
                size += len(piece)
                if size > store.MAX_SAVED:
                    raise HTTPException(413, "the project is too large")
                f.write(piece)
            f.seek(0)
            studio.forget(pid)
            try:
                await run_in_threadpool(store.bring_back, p, f)
            except store.StoreError as e:
                raise HTTPException(400, str(e))
        return {"ok": True}

    @app.put("/projects/{pid}/dossier", dependencies=guarded)
    async def put_dossier(pid: str, request: Request) -> dict:
        p = held(pid)
        text = (await request.body()).decode("utf-8", "replace")
        if len(text) > 200_000:
            raise HTTPException(400, "dossier too large")
        try:
            store.write_dossier(p, text)
        except store.StoreError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "bytes": len(text)}

    @app.put("/projects/{pid}/assets/{name}", dependencies=guarded)
    async def put_asset(pid: str, name: str, request: Request, replace: bool = False) -> dict:
        from sparrow.workshop.look import base_path
        p = held(pid)
        try:
            rel = store.save_asset(p, name, await request.body(), replace=replace)
        except store.StoreError as e:
            raise HTTPException(400, str(e))
        # public/ is served at the site root, under the preview's base path.
        src = f"{base_path(p.workspace)}/{rel.removeprefix('public/')}"
        return {"path": rel, "src": src}

    @app.post("/projects/{pid}/build", dependencies=guarded)
    def build(pid: str) -> dict:
        p = held(pid)
        if studio.busy(pid):
            raise HTTPException(409, "a studio turn is running")
        return studio_mod.build(cfg, p)

    @app.post("/projects/{pid}/cancel", dependencies=guarded)
    def cancel(pid: str) -> dict:
        """Stop the running turn and roll its edits back (`Studio.cancel`)."""
        return {"stopped": studio.cancel(pid)}

    @app.post("/projects/{pid}/turns", dependencies=guarded)
    def turn(pid: str, body: TurnBody) -> StreamingResponse:
        p = held(pid)
        if not body.message.strip():
            raise HTTPException(400, "empty message")
        if studio.busy(pid):
            raise HTTPException(409, "a studio turn is already running")
        feed = feeds[pid] = _Feed(body.turn, studio.turn(
            p, body.message, body.llm_token, body.look, body.fresh,
            **({"look_only": True} if body.look_only else {})))
        return StreamingResponse(feed.follow(), media_type="text/event-stream")

    @app.get("/projects/{pid}/turns/{turn}", dependencies=guarded)
    def turn_again(pid: str, turn: str, after: int = 0) -> StreamingResponse:
        proj(pid)
        feed = feeds.get(pid)
        if feed is None or feed.turn != turn:
            raise HTTPException(404, "no such turn here")
        return StreamingResponse(feed.follow(after), media_type="text/event-stream")

    @app.get("/projects/{pid}/pages", dependencies=guarded)
    def pages(pid: str) -> list[str]:
        return store.routes(held(pid).export)

    @app.get("/projects/{pid}/links", dependencies=guarded)
    def links(pid: str) -> list[dict]:
        from sparrow.workshop.look import base_path
        p = held(pid)
        return store.broken_links(p.export, base_path(p.workspace))

    @app.get("/projects/{pid}/shots", dependencies=guarded)
    def shots(pid: str, route: str = "/") -> list[dict]:
        from sparrow.workshop import look
        p = held(pid)
        if route not in store.routes(p.export):
            raise HTTPException(404, f"no built page {route!r}")
        return look.shoot(p.export, look.base_path(p.workspace), [route])

    @app.get("/projects/{pid}/still", dependencies=guarded)
    def still(pid: str) -> Response:
        from sparrow.workshop import look
        p = held(pid)
        if not files.is_file(p.workspace, "out/index.html"):
            raise HTTPException(404, "nothing is built yet")
        return Response(look.still(p.export, look.base_path(p.workspace)),
                        media_type="image/jpeg")

    @app.get("/projects/{pid}/measure", dependencies=guarded)
    def measure(pid: str, route: str = "/") -> dict:
        from sparrow.workshop import look
        p = held(pid)
        return look.measure(p.export, look.base_path(p.workspace), route)

    @app.get("/projects/{pid}/checkpoints", dependencies=guarded)
    def checkpoints(pid: str) -> list[dict]:
        return store.checkpoints(held(pid))

    def _restore(pid: str, fn) -> dict:
        p = held(pid)
        if studio.busy(pid):
            raise HTTPException(409, "a studio turn is running")
        try:
            cid = fn(p)
        except store.StoreError as e:
            raise HTTPException(400, str(e))
        return {"checkpoint": cid, "checkpoints": store.checkpoints(p, limit=5)}

    @app.post("/projects/{pid}/undo", dependencies=guarded)
    def undo(pid: str) -> dict:
        return _restore(pid, store.undo)

    @app.post("/projects/{pid}/restore/{cid}", dependencies=guarded)
    def restore(pid: str, cid: str) -> dict:
        return _restore(pid, lambda p: store.restore(p, cid, f"Restored {cid}"))

    @app.api_route("/projects/{pid}/preview/{path:path}", methods=["GET", "HEAD"],
                   dependencies=guarded)
    def preview(pid: str, path: str = "") -> FileResponse:
        try:
            return _BuiltFile(held(pid).workspace, f"out/{path}")
        except OSError:
            raise HTTPException(404, "not built")

    return app
