"""The LLM gateway: the only way an agent in the workshop reaches a model.

The workshop holds no provider key. When the office starts a studio turn it
mints a token bound to one project and hands it to the workshop; the agent
sends it as an ordinary bearer key, and this gateway swaps it for the real
credential on the way out. A leaked token is worth one project's studio
session for a few hours, against one route, one model — not the office's key.

It runs as its OWN process on its own port, beside the office on the office's
machine:

    uv run uvicorn sparrow.gateway:app --port 8001

because the workshop must be able to reach it and must not be able to reach
the office API. Mounted inside the office it shared a port with
`GET /projects`, and an agent in the jail could read every project's
blackboard with one curl (measured). As a separate listener, the workshop
host's firewall admits this port and nothing else.

Tokens are signed rather than stored, so the office that mints them and the
gateway that checks them share a secret (GATEWAY_SECRET) instead of memory.
There is no revocation; expiry is the bound.

The workshop asks for the model "studio". Which real model that is gets decided
here from `providers.MODELS` — the same table every other agent uses — so
changing the office's provider changes the studio with it, and the workshop
never learns a model name worth caring about.

The gateway speaks OpenAI chat-completions and normalizes the one quirk the
gpt-5 line has (see `OpenAIProvider.complete`): it takes max_completion_tokens
and rejects temperature. A client that does not know "studio" is a gpt-5 model
cannot be expected to know that.
"""

from __future__ import annotations

import contextlib
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from sparrow import db, limits, media, telemetry, vault
from sparrow.providers import (CACHE_READ_RATE, MODELS, PRICES, Tier,
                               azure_headers)

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

STUDIO_MODEL = "studio"
TOKEN_TTL = 12 * 3600
# A token with less than this left is replaced rather than reused, so a turn
# never starts on a token that expires halfway through it.
REUSE_MARGIN = 3600
_PID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _secret() -> bytes:
    s = os.environ.get("GATEWAY_SECRET", "")
    if len(s) < 32:
        raise HTTPException(503, "GATEWAY_SECRET is not set (32+ characters)")
    return s.encode()


def _sign(body: str) -> str:
    mac = hmac.new(_secret(), body.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


# What a project's agent may generate. One letter per kind so the token stays
# short; the office decides the set when it issues the token (today every kind,
# from STUDIO_ASSET_KINDS; later per user), the gateway enforces it.
ASSET_CAPS = {"image": "i", "video": "v"}


def default_caps() -> str:
    kinds = os.environ.get("STUDIO_ASSET_KINDS", "image,video")
    return "".join(ASSET_CAPS[k.strip()] for k in kinds.split(",") if k.strip() in ASSET_CAPS) or "-"


class Tokens:
    """Signed, project-bound, expiring bearer tokens: `stu.<pid>.<exp>.<caps>.<sig>`.

    `caps` names what the agent holding it may generate (see ASSET_CAPS); it
    is inside the signature, so neither the agent nor the workshop can widen
    it. `issue` remembers the last token per project so a warm agent runtime
    keeps the token it started with; an office restart forgets that, and the
    next turn simply starts the runtime again with a new one.
    """

    def __init__(self) -> None:
        self._last: dict[str, tuple[str, int, str]] = {}
        self._lock = threading.Lock()

    def issue(self, pid: str, caps: str | None = None) -> str:
        if not _PID.match(pid):
            raise ValueError(f"invalid project id {pid!r}")
        caps = caps if caps is not None else default_caps()
        now = int(time.time())
        with self._lock:
            tok, exp, had = self._last.get(pid, ("", 0, ""))
            if exp - now > REUSE_MARGIN and had == caps:
                return tok
            exp = now + TOKEN_TTL
            body = f"{pid}.{exp}.{caps}"
            tok = f"stu.{body}.{_sign(body)}"
            self._last[pid] = (tok, exp, caps)
            return tok

    @staticmethod
    def claims(token: str) -> tuple[str, str] | None:
        """(project, caps) of a valid, unexpired token, or None."""
        parts = token.split(".")
        if len(parts) != 5 or parts[0] != "stu" or not _PID.match(parts[1]):
            return None
        pid, exp, caps, sig = parts[1], parts[2], parts[3], parts[4]
        if not exp.isdigit() or int(exp) <= time.time() or not re.fullmatch(r"[a-z-]{1,8}", caps):
            return None
        if not hmac.compare_digest(sig, _sign(f"{pid}.{exp}.{caps}")):
            return None
        return pid, caps

    @classmethod
    def check(cls, token: str) -> str | None:
        """The project a valid, unexpired token belongs to, or None."""
        c = cls.claims(token)
        return c[0] if c else None


TOKENS = Tokens()


@dataclass(frozen=True)
class Upstream:
    base: str
    headers: dict[str, str]
    model: str
    auth: httpx.Auth | None = None


def upstream() -> Upstream:
    """Where studio requests go, derived from the office's provider setting."""
    name = (os.environ.get("SPARROW_PROVIDER") or "openai").lower()
    if name not in MODELS:
        raise HTTPException(503, f"provider {name!r} is unknown")
    model = MODELS[name][Tier.TOP]
    if name == "azure":
        key = os.environ.get("AZURE_APIM_KEY")
        base = os.environ.get("AZURE_APIM_BASE_URL", "").strip()
        if not base:
            raise HTTPException(503, "AZURE_APIM_BASE_URL is not set")
        headers = azure_headers(key or "")
    elif name == "openai":
        key = os.environ.get("OPENAI_API_KEY")
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        headers = {"authorization": f"Bearer {key}"}
    else:
        # Anthropic does not speak chat-completions natively; the studio agent
        # does. Not worth an adapter until someone runs the office on it.
        raise HTTPException(503, f"the studio gateway does not support provider {name!r}")
    if not key:
        raise HTTPException(503, f"provider {name!r} has no key configured")
    return Upstream(base.rstrip("/"), headers, model)


def normalize(body: dict, model: str) -> dict:
    body = {**body, "model": model}
    if model.startswith(("gpt-5", "gpt-6")):
        if "max_tokens" in body:
            body.setdefault("max_completion_tokens", body.pop("max_tokens"))
        # Azure's Responses API rejects a limit under 16; the studio runtime
        # sends 1 for probes and compaction, which failed the whole turn.
        if isinstance(body.get("max_completion_tokens"), int):
            body["max_completion_tokens"] = max(16, body["max_completion_tokens"])
        body.pop("temperature", None)
    if body.get("stream"):
        # Always, whatever the caller asked for: without it a stream says
        # nothing of what it used, and the call was never counted.
        given = body.get("stream_options")
        body["stream_options"] = {**(given if isinstance(given, dict) else {}),
                                  "include_usage": True}
    return body


# ── usage ──────────────────────────────────────────────────────────────────
# The studio's spend was invisible: the B+ build ran fourteen calls and the only
# cost figure anyone could give was an estimate. The gateway is the one place
# every agent call passes, so it records what each one used, per project.

USAGE_LOG = Path(__file__).resolve().parents[3] / "logs" / "gateway-usage.jsonl"
PROJECTS = Path(__file__).resolve().parents[3] / "projects"
_usage_lock = threading.Lock()


def _provider() -> str:
    return (os.environ.get("SPARROW_PROVIDER") or "openai").lower()


def record_usage(pid: str, model: str, usage: dict, estimated: bool = False) -> dict:
    prompt = int(usage.get("prompt_tokens") or 0)
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    output = int(usage.get("completion_tokens") or 0)
    pin, pout = PRICES.get(_provider(), PRICES["openai"])[Tier.TOP]
    cost = ((prompt - cached) * pin + cached * pin * CACHE_READ_RATE + output * pout) / 1e6
    if model.startswith("backup:"):
        # Billed in ElevenLabs credits, not dollars, and the hosted adapter's
        # token counts are its own estimate (it counted base64 images as text:
        # 495k "input" for a 50k call). Tokens are kept as reported; dollars
        # are not invented from them.
        cost = 0.0
    row = {"ts": time.time(), "pid": pid, "model": model, "input": prompt,
           "cached": cached, "output": output, "cost": round(cost, 6), "ref": db.new_ref()}
    if estimated:
        row["estimated"] = True
    db.spent("agent", json.dumps(row))
    with _usage_lock:
        USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_LOG.open("a") as f:
            f.write(json.dumps(row) + "\n")
    return row


def usage_since(pid: str, since: float) -> dict:
    """What a project's agent used from `since` on: calls, tokens, cost."""
    tot = {"calls": 0, "input": 0, "cached": 0, "output": 0, "cost": 0.0}
    if not USAGE_LOG.is_file():
        return tot
    for line in USAGE_LOG.read_text().splitlines():
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("pid") == pid and r.get("ts", 0) >= since:
            tot["calls"] += 1
            for k in ("input", "cached", "output", "cost"):
                tot[k] += r.get(k, 0)
    tot["cost"] = round(tot["cost"], 4)
    return tot


def usage_in_stream(tail: bytes) -> dict | None:
    """The last `usage` object in the tail of an SSE response, if any."""
    found = None
    for line in tail.decode(errors="ignore").splitlines():
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        try:
            u = json.loads(line[6:]).get("usage")
        except (json.JSONDecodeError, AttributeError):
            continue
        if u:
            found = u
    return found


# Rough, and only for a call that ended before it said what it used: the caller
# hung up, or the connection broke. It was billed all the same, and a call left
# out of the log is one the daily caps never see.
PICTURE_TOKENS = 1500


def estimate_usage(payload: dict, events: int) -> dict:
    """Four characters a token for the text, a flat figure for each picture
    (its base64 is not text), and one token for each streamed event."""
    chars = pictures = 0

    def walk(v) -> None:
        nonlocal chars, pictures
        if isinstance(v, str):
            chars += len(v)
        elif isinstance(v, dict):
            if v.get("type") in _IMAGE_PARTS:
                pictures += 1
            else:
                for x in v.values():
                    walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(payload.get("messages"))
    walk(payload.get("tools"))
    return {"prompt_tokens": chars // 4 + pictures * PICTURE_TOKENS, "completion_tokens": events}


# ── the ceiling on an edit ─────────────────────────────────────────────────
# The office checks the daily caps before an edit starts, and then the agent
# holds a token for hours. A build has no ceiling (a site being built always
# finishes); everything else does. Calls still in the air are counted at a
# typical price, or a hundred sent at once would all pass on the same figure.

CALL_GUESS = 0.5
_CALL_LIFE = 900
_in_air: dict[str, dict[object, float]] = {}


def _admit(pid: str) -> object:
    """Let one model call through, or 403. Returns the key to `_land` it with."""
    cap = limits.edit_max()
    since = limits.capped_since(PROJECTS / pid) if cap else None
    now, key = time.time(), object()
    with _usage_lock:
        # Dropped by age as well: a caller gone before its answer began never lands.
        air = _in_air[pid] = {k: t for k, t in _in_air.get(pid, {}).items()
                              if now - t < _CALL_LIFE}
        if since is not None:
            spent = usage_since(pid, since)["cost"] + len(air) * CALL_GUESS
            if spent >= cap + limits.EDIT_GRACE:
                _log(f"{pid}: edit ceiling reached (${spent:.2f}); call refused")
                # Not 429: a client waits and tries that again.
                raise HTTPException(403, "this edit has reached its spending limit")
        air[key] = now
    return key


def _land(pid: str, key: object) -> None:
    with _usage_lock:
        _in_air.get(pid, {}).pop(key, None)


# ── backup route: text-only calls ──────────────────────────────────────────
# Measured on the voiceowl builds of 2026-12-10..13: Azure stalls hit the build
# agent's heaviest calls — planning right after it looked at the references,
# writing the whole page — and every one of them carried 6-10 pictures. The
# backup, VoiceOwl's hosted ElevenLabs adapter, serves the same model names but
# runs with images off, so a picture call sent there is built blind. Pictures
# therefore never leave Azure: those calls get the agent's own longer wait
# (studio.py) instead. Text-only calls — the agent's first steps, anything the
# office sends without pictures — switch when Azure errors, refuses (429/403
# are what an exhausted budget most likely looks like; there is no balance
# endpoint), or has not started answering within FIRST_BYTE_WAIT.
#
# After Azure fails, text calls try the backup FIRST for BACKUP_HOLD seconds,
# so an outage costs one wait, not one per call. The backup has its own limit
# and rest period: on 2026-12-11 its origin went down behind Cloudflare and
# every call to it hung instead of failing.

BACKUP_BASE = os.environ.get("BACKUP_LLM_BASE_URL", "https://hawk.voiceowl.ai/mcp-elevenlabs/v1")
FIRST_BYTE_WAIT = float(os.environ.get("GATEWAY_FIRST_BYTE_WAIT", "60"))
BACKUP_FIRST_BYTE_WAIT = float(os.environ.get("GATEWAY_BACKUP_FIRST_BYTE_WAIT", "90"))
BACKUP_HOLD = float(os.environ.get("GATEWAY_BACKUP_HOLD", "300"))
BACKUP_REST = float(os.environ.get("GATEWAY_BACKUP_REST", "300"))
SWITCH_STATUSES = {401, 402, 403, 429}
_IMAGE_PARTS = ("image_url", "input_image", "image")
_state = {"azure_bad_until": 0.0, "backup_bad_until": 0.0}


def backup_upstream(model: str) -> Upstream | None:
    if (os.environ.get("BACKUP_LLM") or "on").lower() == "off":
        return None
    if vault.url():
        return Upstream(f"{vault.url()}/text", {}, model, vault.Auth())
    key = os.environ.get("ELEVENLABS_API_KEY") or os.environ.get("elevenlabs")
    if not key:
        return None
    return Upstream(BACKUP_BASE.rstrip("/"), {"authorization": f"Bearer {key}"}, model)


def has_pictures(payload: dict) -> bool:
    for m in payload.get("messages") or []:
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") in _IMAGE_PARTS
                                       for p in c):
            return True
    return False


def plan_routes(payload: dict, backup_available: bool, now: float | None = None
                ) -> list[tuple[str, float | None]]:
    """Which routes to try, in order, each with its first-byte limit."""
    now = time.time() if now is None else now
    if (not backup_available or has_pictures(payload)
            or now < _state["backup_bad_until"]):
        return [("azure", None)]
    routes = [("azure", FIRST_BYTE_WAIT), ("backup", BACKUP_FIRST_BYTE_WAIT)]
    if now < _state["azure_bad_until"]:
        routes = [("backup", BACKUP_FIRST_BYTE_WAIT), ("azure", None)]
    return routes


def switches(status: int) -> bool:
    """An answer another route might do better on — not a bad request."""
    return status >= 500 or status in SWITCH_STATUSES


def _log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')}   gateway  {msg}", flush=True)


async def _open(up: Upstream, payload: dict):
    """Send to one upstream and wait for the first body bytes.

    Returns (response, first chunk, iterator over the rest). Headers alone are
    not an answer: the stalls this guards against sent nothing at all.
    """
    req = _http().build_request(
        "POST", f"{up.base}/chat/completions", json={**payload, "model": up.model},
        headers={**up.headers, "content-type": "application/json"})
    r = await _http().send(req, stream=True, auth=up.auth)
    try:
        it = r.aiter_raw()
        first = await anext(it, b"")
    except BaseException:
        await r.aclose()
        raise
    return r, first, it


async def open_with_failover(primary: Upstream, backup: Upstream | None, payload: dict):
    """(upstream, response, first chunk, rest) from whichever route answers, or
    a Response carrying the last error when none does."""
    ups = {"azure": primary, "backup": backup}
    routes = plan_routes(payload, backup is not None)
    last: Response | None = None
    empty = False
    for i, (name, wait) in enumerate(routes):
        up = ups[name]
        t0 = time.time()
        try:
            r, first, rest = await asyncio.wait_for(_open(up, payload), wait)
        except (asyncio.TimeoutError, httpx.TransportError) as e:
            why = (f"no answer in {wait:.0f}s" if isinstance(e, asyncio.TimeoutError)
                   else f"{type(e).__name__}")
            last = Response(json.dumps({"error": {"message": f"{name}: {why}",
                                                  "type": "upstream_error"}}),
                            status_code=504, media_type="application/json")
        else:
            if r.status_code < 400:
                _log(f"{name} first byte {time.time() - t0:.1f}s")
                return up, r, first, rest
            err = first + b"".join([c async for c in rest])
            await r.aclose()
            last = Response(err, status_code=r.status_code,
                            media_type=r.headers.get("content-type", "application/json"))
            empty = empty or (name == "azure" and limits.no_money(r.status_code, err.decode(errors="ignore")))
            if not switches(r.status_code):   # a bad request: no route will do better
                return last
            why = f"HTTP {r.status_code}"
        # Remembered even when this call could not switch (it had pictures):
        # the next text call then goes to the backup without waiting first.
        if name == "azure" and backup is not None:
            _state["azure_bad_until"] = time.time() + BACKUP_HOLD
        elif name == "backup":
            _state["backup_bad_until"] = time.time() + BACKUP_REST
        if i + 1 < len(routes):
            _log(f"{name} failed ({why}) → trying {routes[i + 1][0]}")
        elif len(routes) > 1:
            _log(f"{name} failed ({why}); no route left")
    assert last is not None
    if empty:
        limits.ran_out()
    return last


router = APIRouter(prefix="/llm/v1", tags=["gateway"], include_in_schema=False)
_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=20))
    return _client


@router.post("/chat/completions")
async def chat_completions(request: Request) -> Response:
    auth = request.headers.get("authorization", "")
    token = auth.removeprefix("Bearer ").strip()
    pid = TOKENS.check(token) if token else None
    if pid is None:
        raise HTTPException(401, "invalid or expired studio token")
    try:
        body = json.loads(await request.body())
    except json.JSONDecodeError:
        raise HTTPException(400, "body is not JSON")
    if body.get("model") != STUDIO_MODEL:
        raise HTTPException(400, f"only the {STUDIO_MODEL!r} model is served here")
    primary = upstream()
    payload = normalize(body, primary.model)
    call = await asyncio.to_thread(_admit, pid)
    try:
        opened = await open_with_failover(primary, backup_upstream(primary.model), payload)
    except BaseException:
        _land(pid, call)
        raise
    if isinstance(opened, Response):
        _land(pid, call)
        return opened
    up, r, first, rest = opened

    async def relay():
        tail = b""
        events = 0

        async def chunks():
            if first:
                yield first
            async for c in rest:
                yield c

        try:
            async for chunk in chunks():
                # The tail is enough for a stream (usage is its last event); a
                # plain response is one JSON body and must be read whole.
                tail = (tail + chunk)[-32768:] if payload.get("stream") else tail + chunk
                events += chunk.count(b"data: ")
                yield chunk
        finally:
            # Counted before anything is awaited: when the caller has hung up
            # this task is being cancelled, and an await here may not return.
            _land(pid, call)
            try:
                try:
                    usage = (usage_in_stream(tail) if payload.get("stream")
                             else json.loads(tail).get("usage"))
                except (ValueError, AttributeError):
                    usage = None
                record_usage(pid, up.model if up is primary else f"backup:{up.model}",
                             usage or estimate_usage(payload, events), estimated=not usage)
            except (ValueError, AttributeError, TypeError, OSError):
                pass        # accounting never fails a request
            await r.aclose()

    return StreamingResponse(relay(), status_code=r.status_code,
                             media_type=r.headers.get("content-type"))


@contextlib.asynccontextmanager
async def _lifespan(_: FastAPI):
    from sparrow import memory
    memory.start()
    db.start()
    yield


app = FastAPI(title="sparrow gateway", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=_lifespan)
app.include_router(router)


@app.get("/health")
def health() -> dict:
    return {"ok": True}


# ── assets: the agent's generate_asset tool, served over MCP ────────────────
# The studio agent calls this the way it calls any tool; the owner never sees
# an asset screen. It lives here, beside the model route, for the same reason:
# the provider key (ElevenLabs) is the office's, and the agent reaches it only
# through a project-bound token whose signed caps say which kinds it may make.
# Minimal Streamable HTTP: one JSON-RPC request per POST, answered as JSON.

MCP_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
_KIND_SHAPES = {"image": ("wide", "square", "tall"), "video": ("wide", "tall")}

MCP_INSTRUCTIONS = (
    "generate_asset makes new images and short video clips for this website and saves "
    "them into public/assets/. Use it when a change needs imagery that does not exist "
    "yet. Never use it to replace the owner's own photos or product screenshots, and "
    "never for anything that must be read — interface text, data, logos come out as "
    "gibberish. Generated imagery is illustrative: never present it as the owner's real "
    "product, team or customers."
)


def _tool(caps: str) -> dict | None:
    kinds = [k for k, c in ASSET_CAPS.items() if c in caps]
    if not kinds:
        return None
    return {
        "name": "generate_asset",
        "description": (
            "Generate an image" + (" or a short video clip" if "video" in kinds else "")
            + " for the website and save it in public/assets/. Write the prompt like an "
            "art director — subject, composition, light, palette — matched to the imagery "
            "treatment in AGENTS.md. Returns at once with the src, reserved as a placeholder "
            "of the final size; the real file replaces it in the background (an image in "
            "about a minute, a video in several) with no rebuild. Call it for every asset "
            "the change needs, one after another, then keep working — never wait for one. "
            "Generate only what the page will use."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": kinds},
                "prompt": {"type": "string", "description": "What it must show, in detail."},
                "shape": {"type": "string", "enum": ["wide", "square", "tall"],
                          "description": "wide 3:2 (video 16:9) · square 1:1 (images only) · "
                                         "tall 2:3 (video 9:16)"},
                "filename": {"type": "string",
                             "description": "Short lowercase name without extension, e.g. 'pricing-hero'."},
            },
            "required": ["kind", "prompt", "shape", "filename"],
            "additionalProperties": False,
        },
    }


def _ext(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp":
        return "mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    return "png"


# Generation runs here, off the agent's turn. The tool used to answer only once
# the file existed — under a minute per image, minutes per video — and the
# agent sat idle the whole time: 3.4 minutes on one hero video, and six images
# made strictly one after another on a studio turn. Now a call reserves its
# file and answers at once; the agent builds around a placeholder of the final
# size while this pool makes the real thing.
_GEN_POOL = None
_GEN_LOCK = threading.Lock()

# Pixel sizes of the placeholder, per shape. The real image replaces it at the
# same src, so the layout the agent builds against is the one that ships.
_PLACEHOLDER_PX = {"wide": (1536, 1024), "square": (1024, 1024), "tall": (1024, 1536)}
# Not a playable video — a reserved name. The <video> shows its poster until
# the real file lands at the same src.
_VIDEO_PLACEHOLDER = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"


def _pool():
    global _GEN_POOL
    with _GEN_LOCK:
        if _GEN_POOL is None:
            from concurrent.futures import ThreadPoolExecutor
            _GEN_POOL = ThreadPoolExecutor(
                max_workers=int(os.environ.get("SPARROW_ASSET_WORKERS", "4")),
                thread_name_prefix="asset")
        return _GEN_POOL


def _placeholder(kind: str, shape: str) -> bytes:
    if kind == "video":
        return _VIDEO_PLACEHOLDER
    import io

    from PIL import Image
    buf = io.BytesIO()
    # One flat colour: what the office's own stand-in check recognises
    # (`agent_build._still_stand_in`), so a slot still waiting is never
    # mistaken for a finished image.
    Image.new("RGB", _PLACEHOLDER_PX.get(shape, (1536, 1024)), (214, 214, 214)).save(buf, "PNG")
    return buf.getvalue()


def _as_png(data: bytes) -> bytes:
    """The reserved name ends in .png; keep the bytes honest to it."""
    if _ext(data) == "png":
        return data
    import io

    from PIL import Image
    with Image.open(io.BytesIO(data)) as im:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "PNG")
        return buf.getvalue()


def site_changed(pid: str) -> None:
    """Note that a site in the workshop now looks different. `studio.json` is
    the record of the handover; its date is when the site last changed, which
    is how the card's picture knows it is out of date (`api.thumb`)."""
    try:
        os.utime(PROJECTS / pid / "studio.json")
    except OSError:
        pass        # not handed over yet: the first version's picture comes later


def _finish_asset(pid: str, kind: str, prompt: str, shape: str, name: str,
                  claim: dict | None = None) -> None:
    """Make the real asset and put it where the placeholder is. A failure leaves
    the placeholder: the page still builds, and the owner sees a flat slot
    instead of a broken one."""
    from sparrow import eleven
    from sparrow.workshop.client import Workshop
    try:
        with telemetry.trace(pid), media.holding(claim):
            data = (eleven.generate(prompt, shape=shape) if kind == "image"
                    else eleven.motion(prompt, shape=shape))
        note = ""
        if kind == "image":
            data = _as_png(data)
        else:
            # As the first build does: raw, a clip is tens of MB with a visible
            # jump where it repeats.
            from sparrow.agents.curator import seamless_loop
            data, note = seamless_loop(data)
        Workshop().put_asset(pid, name, data, replace=True)
        site_changed(pid)
        telemetry.emit(telemetry.Event(time.time(), "image", f"{name} ready ({len(data) // 1024} KB)"
                                       + (f" · {note}" if note else ""),
                                       project=pid),
                       console=f"  asset     {pid}/{name} ready, {len(data) // 1024} KB")
    except Exception as e:  # noqa: BLE001 — a background job has no caller to raise to
        telemetry.emit(telemetry.Event(time.time(), "error",
                                       f"{name} could not be generated: {type(e).__name__}: {e}"[:400],
                                       project=pid),
                       console=f"  asset     {pid}/{name} FAILED: {type(e).__name__}: {str(e)[:200]}")


def generate_asset(pid: str, caps: str, args: dict, wait: bool = False) -> tuple[str, bool]:
    """Run one generate_asset call. Returns (text for the agent, is_error).

    Reserves the file with a placeholder of the final size, answers at once,
    and generates in the background (`wait=True` runs it inline — tests).
    """
    from sparrow.workshop.client import Workshop, WorkshopError

    kind = str(args.get("kind", ""))
    if kind not in ASSET_CAPS:
        return f"kind must be one of {', '.join(ASSET_CAPS)}", True
    if ASSET_CAPS[kind] not in caps:
        return (f"This project is not allowed to generate {kind}. Use existing assets, "
                "or tell the owner it needs their permission."), True
    prompt = str(args.get("prompt", "")).strip()
    if len(prompt) < 12:
        return "prompt is too short — describe what the asset must show", True
    shape = str(args.get("shape", "wide"))
    if shape not in _KIND_SHAPES[kind]:
        return f"shape for {kind} must be one of {', '.join(_KIND_SHAPES[kind])}", True
    stem = re.sub(r"[^a-z0-9-]+", "-", str(args.get("filename", "")).lower()).strip("-")[:50]
    stem = stem or f"{kind}-{int(time.time())}"
    claim, refused = media.claim(pid, kind, PROJECTS)
    if refused:
        return (f"{refused}, so no new {kind} can be made now. Do not call generate_asset for "
                f"another {kind} in this change. Finish it with what is already in "
                f"public/assets/ or without new imagery, and tell the owner in one plain "
                f"sentence that this is why there is no new {kind}."), True
    try:
        # Reserved now; the workshop picks a free name if this one is taken.
        saved = Workshop().put_asset(pid, f"{stem}.{'png' if kind == 'image' else 'mp4'}",
                                     _placeholder(kind, shape))
    except WorkshopError as e:
        media.refund(claim)
        return f"The {kind} could not be reserved: {e.detail}", True
    name = saved["path"].rsplit("/", 1)[-1]
    job = (pid, kind, prompt[:2000], shape, name, claim)
    if wait:
        _finish_asset(*job)
    else:
        _pool().submit(_finish_asset, *job)
    how_long = "about a minute" if kind == "image" else "several minutes"
    usage = ("Put it in the page now with a poster image of the same scene "
             "(`<video poster=…>`), muted, looping, playsInline, autoPlay."
             if kind == "video" else "Put it in the page now.")
    return (f"Reserved {saved['path']}. Use src=\"{saved['src']}\" — the base path is "
            f"required. It exists already as a flat placeholder of the final size and the "
            f"real {kind} replaces it at the same src in {how_long}, with no rebuild. "
            f"{usage} Do not wait for it and do not call generate_asset again for it — "
            f"carry on with the rest of the change. It is generated: illustrative, never "
            f"the owner's real product, people or customers."), False


def _rpc_result(rid, result) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _rpc_error(rid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


async def _handle(msg: dict, pid: str, caps: str) -> dict | None:
    from starlette.concurrency import run_in_threadpool

    rid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
    if rid is None:  # a notification: nothing to answer
        return None
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _rpc_result(rid, {
            "protocolVersion": asked if asked in MCP_PROTOCOLS else MCP_PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "sparrow-studio", "version": "1"},
            "instructions": MCP_INSTRUCTIONS,
        })
    if method == "ping":
        return _rpc_result(rid, {})
    if method == "tools/list":
        tool = _tool(caps)
        return _rpc_result(rid, {"tools": [tool] if tool else []})
    if method == "tools/call":
        if params.get("name") != "generate_asset" or _tool(caps) is None:
            return _rpc_error(rid, -32602, f"unknown tool {params.get('name')!r}")
        text, is_error = await run_in_threadpool(
            generate_asset, pid, caps, params.get("arguments") or {})
        return _rpc_result(rid, {"content": [{"type": "text", "text": text}], "isError": is_error})
    return _rpc_error(rid, -32601, f"method not found: {method}")


@app.post("/mcp")
async def mcp(request: Request) -> Response:
    token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    claims = Tokens.claims(token) if token else None
    if claims is None:
        raise HTTPException(401, "invalid or expired studio token")
    try:
        body = json.loads(await request.body())
    except json.JSONDecodeError:
        return Response(json.dumps(_rpc_error(None, -32700, "parse error")),
                        media_type="application/json", status_code=400)
    msgs = body if isinstance(body, list) else [body]
    out = [r for m in msgs if isinstance(m, dict) and (r := await _handle(m, *claims)) is not None]
    if not out:
        return Response(status_code=202)
    payload = out if isinstance(body, list) else out[0]
    return Response(json.dumps(payload), media_type="application/json")


@app.get("/mcp")
def mcp_stream() -> Response:
    # No server-initiated messages: the spec's answer is 405 on the GET stream.
    return Response(status_code=405)


@app.delete("/mcp")
def mcp_end() -> Response:
    return Response(status_code=200)
