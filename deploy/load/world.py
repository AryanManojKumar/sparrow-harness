"""Everything outside the office, pretended: the AI, the picture maker, and the
rooms. It answers at the pace of real ones (measured on a real build) divided by
SPEED, with answers and files of real size taken from one finished project.

    uvicorn world:app --port 9000      MATERIAL=<folder made by material.py>
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import os
import re
import tarfile
import time
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

M = Path(os.environ["MATERIAL"])
SPEED = float(os.environ.get("SPEED", "4"))
ME = os.environ.get("ME", "http://world:9000")
GATEWAY = os.environ.get("GATEWAY", "http://office:8001")
CALLS = int(os.environ.get("AGENT_CALLS", "19"))        # one real build
said = json.loads((M / "answers.json").read_text())
KINDS = ["hero", "feature-grid", "product-showcase", "feature-detail", "testimonials", "stats", "cta"]
count = {"ai": 0, "agent": 0, "agent_failed": 0, "pictures": 0, "rooms": 0, "most_rooms": 0}
rooms: dict[str, dict] = {}


def took(seconds: float):
    return asyncio.sleep(seconds / SPEED)


# ── the AI, as the office asks it ───────────────────────────────────────────

def answer(system: str, user: str) -> tuple[float, str]:
    """(seconds a real one takes, what it says)"""
    if system.startswith("You label sections"):
        rows = re.findall(r"^(\d+)\. <", user, re.M)
        kinds = ["nav", *KINDS]
        return 4, json.dumps({"labels": [
            {"index": int(i), "type": "footer" if n == len(rows) - 1 else kinds[n % len(kinds)],
             "confidence": "high"} for n, i in enumerate(rows)]})
    if system.startswith("You pick ONE"):
        site = re.search(r"<skeletons>\n([^:\n]+):", user).group(1)
        return 4, json.dumps({"primary": site, "why": "it fits", "runner_up": "", "rejected": {}})
    if system.startswith("You rank several"):
        site = re.search(r"\[([^\]]+)\] pos", user).group(1)
        return 4, json.dumps({"winner": site, "why": "it fits", "order": [site], "adopt": ["one idea"]})
    if system.startswith("You are looking at one real website"):
        return 20, json.dumps(said["reading"])
    if system.startswith("You write the structural spec"):
        return 5, json.dumps({"purpose": "Say it once.", "slots": ["headline", "body", "item[]"],
                              "assets": ["A wide photograph of the room"],
                              "structure": "A headline over one picture."})
    if system.startswith("You are the design lead"):
        return 68, json.dumps(said["design"])
    if system.startswith("You write the copy"):
        slots = [s.strip() for s in re.search(r"^slots: (.*)$", user, re.M).group(1).split(",")]
        here = re.search(r"^id: (.*)$", user, re.M).group(1)
        return 4, json.dumps({"slots": {s: [f"{here} one", f"{here} two"] if s.endswith("[]")
                                        else f"{here}: words for {s}" for s in slots},
                              "source": dict.fromkeys(slots, "drafted"), "asks": []})
    return 5, "[]"


async def ai(request: Request) -> Response:
    body = await request.json()
    if body.get("stream"):
        return await agent_ai(body)
    count["ai"] += 1
    system = user = ""
    for m in body["messages"]:
        text = m["content"] if isinstance(m["content"], str) else "\n".join(
            p.get("text", "") for p in m["content"] if p["type"] == "text")
        if m["role"] == "system":
            system = text
        else:
            user = text
    seconds, text = answer(system, user)
    await took(seconds)
    return JSONResponse({"id": "x", "object": "chat.completion", "created": 1, "model": body["model"],
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": text}}],
                         "usage": {"prompt_tokens": len(system + user) // 4,
                                   "completion_tokens": len(text) // 4, "total_tokens": 1}})


async def agent_ai(body: dict) -> Response:
    """One call of the building agent: 1,000 tokens over about 12 seconds."""
    async def stream():
        for i in range(250):
            yield b"data: " + json.dumps(
                {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                 "choices": [{"index": 0, "delta": {"content": "some words of code "}}]}).encode() + b"\n\n"
            await took(12 / 250)
        yield b"data: " + json.dumps({"id": "x", "choices": [], "usage": {
            "prompt_tokens": 60000, "completion_tokens": 1000, "total_tokens": 61000}}).encode() + b"\n\n"
        yield b"data: [DONE]\n\n"
    await took(4)
    return StreamingResponse(stream(), media_type="text/event-stream")


# ── the picture maker ───────────────────────────────────────────────────────

async def picture_new(request: Request) -> Response:
    await request.body()
    count["pictures"] += 1
    return JSONResponse({"id": f"p{time.monotonic():.3f}"})


async def picture_state(request: Request) -> Response:
    asked = float(request.path_params["gid"][1:])
    done = time.monotonic() - asked > 65 / SPEED
    return JSONResponse({"status": "completed" if done else "pending", "content_url": f"{ME}/picture.png"})


# ── the rooms ───────────────────────────────────────────────────────────────

async def room_new(request: Request) -> Response:
    name = request.path_params["name"]
    rooms[name] = {"ready": time.monotonic() + 15 / SPEED, "busy": False, "stop": False, "held": False}
    count["rooms"] += 1
    count["most_rooms"] = max(count["most_rooms"], len(rooms))
    return JSONResponse({})


async def room_gone(request: Request) -> Response:
    rooms.pop(request.path_params["name"], None)
    return JSONResponse({})


async def room_names(_: Request) -> Response:
    return JSONResponse(list(rooms))


async def room(request: Request) -> Response:
    r, what = rooms.get(request.path_params["name"]), request.path_params["path"]
    if r is None or time.monotonic() < r["ready"]:
        return JSONResponse({"detail": "opening"}, 502)
    _, pid, *rest = what.split("/", 2)
    what, get = (rest[0] if rest else ""), request.method == "GET"
    if not get and what not in ("turns", "visit"):
        async for _piece in request.stream():       # received and thrown away
            pass
    if what == "":
        return JSONResponse({"exists": r["held"], "busy": r["busy"], "has_preview": r["held"]},
                            200 if r["held"] else 404)
    if what == "visit":
        ask = await request.json()
        await took(12 if ask.get("html") else 40)
        return FileResponse(M / ("drawn.tar" if ask.get("html") else "visit.tar"), media_type="application/x-tar")
    if what in ("workspace", "saved"):
        if get:
            if what == "saved" and r["busy"]:
                return JSONResponse({"detail": "a studio turn is running"}, 409)
            return FileResponse(M / f"{what}.tgz", media_type="application/gzip")
        r["held"] = True
        return JSONResponse({"ok": True})
    if what == "turns":
        ask = await request.json()
        return StreamingResponse(turn(r, pid, ask), media_type="text/event-stream")
    if what == "build":
        await took(28)
        return JSONResponse({"ok": True, "log": ""})
    if what == "shots":
        await took(6)
        return JSONResponse([{"route": "/", "label": "desktop", "data": said["shot"]}])
    if what == "still":
        await took(2)
        return FileResponse(M / "still.jpg", media_type="image/jpeg")
    if what.startswith("assets/"):
        return JSONResponse({"path": f"public/{what}", "src": f"/projects/{pid}/preview/{what}"})
    if what.startswith("preview"):
        return Response((M / "index.html").read_bytes(), media_type="text/html")
    if what == "cancel":
        r["stop"] = True
        return JSONResponse({"stopped": r["busy"]})
    return JSONResponse({"links": [], "pages": ["/"], "measure": {}, "dossier": {"ok": True},
                         "checkpoints": [{"id": "abc1234", "message": "Built", "at": 1}]}.get(what, {"ok": True}))


WORDS = "x" * 240_000                               # 60,000 tokens, a real call's average
SEEN = base64.b64encode(os.urandom(1_100_000)).decode()     # the screenshots it looks at


async def turn(r: dict, pid: str, ask: dict):
    """What the agent does as the office and gateway see it: model calls through
    the gateway, and a line for each step."""
    calls = 3 if ask.get("look_only") else CALLS if "Build" in ask["message"][:400] else 6
    r["busy"], r["stop"] = True, False

    def tell(**e) -> str:
        return f"data: {json.dumps(e)}\n\n"
    try:
        yield tell(kind="status", text="starting")
        async with httpx.AsyncClient(timeout=600) as c:
            for i in range(calls):
                if r["stop"]:
                    yield tell(kind="error", stopped=True, text="stopped")
                    return
                content = [{"type": "text", "text": WORDS}]
                if i % 3 == 0:
                    content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + SEEN}})
                try:
                    async with c.stream("POST", f"{GATEWAY}/llm/v1/chat/completions",
                                        headers={"authorization": f"Bearer {ask['llm_token']}"},
                                        json={"model": "studio", "stream": True,
                                              "messages": [{"role": "user", "content": content}]}) as a:
                        whole = b"".join([x async for x in a.aiter_bytes()])
                    if a.status_code != 200 or b"[DONE]" not in whole:
                        raise httpx.HTTPError(f"{a.status_code} {whole[:200]!r}")
                    count["agent"] += 1
                except httpx.HTTPError as e:
                    count["agent_failed"] += 1
                    print(f"{pid}: agent call failed: {type(e).__name__} {e}", flush=True)
                yield tell(kind="tool", tool="edit", target="src/app/page.tsx", detail="+3 -3")
                await took(5)
        yield tell(kind="done", reply="Built.", changed=["src/app/page.tsx"], checkpoint="abc1234",
                   reverted=False, screenshots=4)
    finally:
        r["busy"] = False


async def counts(_: Request) -> Response:
    return JSONResponse(count)


app = Starlette(routes=[
    Route("/v1/chat/completions", ai, methods=["POST"]),
    Route("/image", picture_new, methods=["POST"]), Route("/image/{gid}", picture_state),
    Route("/picture.png", lambda _: FileResponse(M / "picture.png")),
    Route("/rooms", room_names), Route("/counts", counts),
    Route("/rooms/{name}", room_new, methods=["PUT"]), Route("/rooms/{name}", room_gone, methods=["DELETE"]),
    Route("/rooms/{name}/{path:path}", room, methods=["GET", "POST", "PUT"]),
])
