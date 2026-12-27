"""How many images and videos were generated, and when to stop making more.

The money caps in `limits` cannot see these: the provider publishes no per-call
price, so they are counted instead. The same rule as money applies — **a site
being built always finishes, with its pictures.** What is refused past a limit
is a new site, and the studio agent's `generate_asset` tool on a finished one;
an edit that needs no new imagery is never blocked.

Two processes generate (the office during a build, the gateway for the agent's
tool), so the count lives in a file both append to, `logs/media-usage.jsonl`.
Like the gateway's usage log it is read back, and must never be rotated.
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

from sparrow import auth, db, limits, telemetry

KINDS = ("image", "video")
_LIMITS = {  # env name, default
    "image": ("SPARROW_DAILY_IMAGES", 40),
    "video": ("SPARROW_DAILY_VIDEOS", 4),
}
_TOTALS = {
    "image": ("SPARROW_TOTAL_DAILY_IMAGES", 150),
    "video": ("SPARROW_TOTAL_DAILY_VIDEOS", 15),
}
# What one site is assumed to need until it has made it. Measured: 10–17
# images and 1–3 videos, retries included.
RESERVE = {"image": 15, "video": 2}

_LOCK = threading.Lock()
# Appending is atomic on Linux and not on Windows, where two pictures recorded
# at the same moment overwrote each other's line and one went uncounted.
_WRITE = threading.Lock()
# The claim the current job already holds, so the provider call does not count
# the same picture twice.
_CLAIM: ContextVar[dict | None] = ContextVar("sparrow_media_claim", default=None)


def _number(setting: tuple[str, int]) -> int:
    name, default = setting
    try:
        return max(0, int(os.environ.get(name) or default))
    except ValueError:
        return default


def user_limit(kind: str) -> int:
    """Per person per rolling 24 hours. 0 turns it off."""
    return _number(_LIMITS[kind])


def total_limit(kind: str) -> int:
    """Everyone together per rolling 24 hours. 0 turns it off."""
    return _number(_TOTALS[kind])


# ── the ledger ──────────────────────────────────────────────────────────────

def _ledger() -> Path:
    return telemetry.LOG_DIR / "media-usage.jsonl"


def _append(row: dict) -> None:
    row = {**row, "ref": db.new_ref()}
    db.spent("media", json.dumps(row))
    try:
        _ledger().parent.mkdir(parents=True, exist_ok=True)
        with _WRITE, _ledger().open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as e:     # a full disk must not lose the picture being made
        telemetry.log_stage("media", "progress", f"usage not recorded: {e}")


def record(kind: str, pid: str | None = None) -> dict:
    """One generation counted. Returns the claim, for `refund`."""
    claim = {"ts": time.time(), "pid": pid or telemetry._project.get() or "?",
             "kind": kind, "n": 1}
    _append(claim)
    _alert(kind)
    return claim


def refund(claim: dict | None) -> None:
    """The provider made nothing, so nothing was used. Same timestamp, so the
    pair leaves the 24-hour window together."""
    if claim:
        _append({**claim, "n": -1})


def used(since: float, pids: set[str] | None = None) -> dict[str, int]:
    """Generations since `since`, by kind (`pids=None`: every project)."""
    out = dict.fromkeys(KINDS, 0)
    known = db.made(since, None if pids is None else sorted(pids))
    if known is not None:
        return out | known
    try:
        lines = _ledger().read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
            if (row["kind"] in out and float(row["ts"]) >= since
                    and (pids is None or row["pid"] in pids)):
                out[row["kind"]] += int(row["n"])
        except (ValueError, KeyError, TypeError):
            continue         # a torn or stray line must not stop the count
    return out


def _alert(kind: str) -> None:
    cap = total_limit(kind)
    if not cap:
        return
    n = used(time.time() - limits.DAY)[kind]
    if n >= 0.9 * cap:
        from sparrow import alerts
        full = n >= cap
        alerts.notify(
            f"media:{kind}:{'full' if full else 'near'}:{time.strftime('%Y-%m-%d')}",
            f"Daily {kind} limit reached" if full else f"{kind.capitalize()}s at 90% of the daily limit",
            f"{n} of {cap} {kind}s in the last 24 hours, everyone together. Sites already "
            "being built still get theirs.")


# ── counting at the provider ────────────────────────────────────────────────

@contextmanager
def holding(claim: dict | None) -> Iterator[None]:
    """Run a job whose generation is already counted by `claim`."""
    tok = _CLAIM.set(claim)
    try:
        yield
    finally:
        _CLAIM.reset(tok)


def held() -> dict | None:
    return _CLAIM.get()


# ── refusing ────────────────────────────────────────────────────────────────

def over(kind_counts: dict[str, int], limit, extra: dict[str, float] | None = None) -> str | None:
    """The first kind at its limit, or None."""
    for kind in KINDS:
        cap = limit(kind)
        if cap and kind_counts[kind] + (extra or {}).get(kind, 0) >= cap:
            return kind
    return None


def claim(pid: str, kind: str, projects: Path) -> tuple[dict | None, str | None]:
    """The agent's tool asks for one more. Returns (claim, None), or
    (None, why not) — counted before the job is queued, so a burst of calls
    cannot all slip under the last free place."""
    sub = auth.read_access(projects / pid)["owner"]
    capped = not (sub and limits.is_uncapped(sub))
    mine, everyone = user_limit(kind), total_limit(kind)
    with _LOCK:
        since = time.time() - limits.DAY
        if limits.first_version_underway(projects / pid):
            # It always gets its pictures, whatever else was made today. Only
            # itself is bounded: a brief asking for a thousand is not a site.
            if capped and mine and used(0.0, {pid})[kind] >= mine:
                return None, f"This site already has {mine} generated {kind}s, the most one may have"
        else:
            if capped and mine:
                theirs = {d.parent.name for d in projects.glob("*/blackboard.json")
                          if auth.read_access(d.parent)["owner"] == sub} | {pid}
                if used(since, theirs)[kind] >= mine:
                    return None, (f"The owner has reached their daily limit of {mine} "
                                  f"generated {kind}s")
            if everyone and used(since)[kind] >= everyone:
                return None, f"Sparrow is at its daily limit for generated {kind}s"
        return record(kind, pid), None
