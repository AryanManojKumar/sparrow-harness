"""How much any one caller may ask for, and how much any one user may spend.

The risk this exists for is money, not load: one signed-in user with
`build:sites` pressing "go" in a loop spends $8–13 a run. So there are three
layers, cheapest first:

1. **Per-IP, before sign-in is checked.** A ceiling on raw requests, so a
   flood of junk tokens costs a dictionary lookup rather than a signature
   check each.
2. **Per-user request budgets**, by what the request does: reading is cheap,
   writing less so, and a request that calls a model (a run, a studio turn, a
   brief, suggestions) has a budget per hour.
3. **Money**: at most N runs in flight per user, a daily spending cap per user,
   and one across all users — sign-up is open, so per-user caps alone add up
   to no cap at all. Counted from the logs, so they survive a restart.

**A site that has started building always finishes.** The caps are checked
before something new starts and never stop work in progress: half a website is
worth nothing to its owner and has already been paid for. What a build in
flight may still cost is set aside instead (`RESERVE`). A build that was paused
or stopped may be carried on past the caps too, but only one a day per user
(`OVER_LIMIT`): otherwise starting ten sites and finishing them later was a way
to spend without limit.

An edit is one at a time per user and also finishes once started. Its own
ceiling (`edit_max`) is far above any real edit, and is there for an agent that
is stuck or has been tricked.

Counters live in this process's memory: right for the single-server demo
(one uvicorn worker), and the first thing that moves to Redis when there is
more than one. The spending cap does not depend on them — it is read from
disk.

Every refusal is a 429 with `Retry-After`, so a client knows when to try
again rather than guessing.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException


@dataclass(frozen=True)
class Budget:
    name: str
    limit: int
    window: float      # seconds


# What a request costs, by what it does. Checked in order; the first match
# decides. `method` None matches any method.
_MODEL_CALLS: list[tuple[str | None, re.Pattern, Budget]] = [
    # Starts or continues paid pipeline work, or an agent turn: the expensive ones.
    ("POST", re.compile(r"^/v1/projects/[^/]+/runs$"), Budget("runs", 10, 3600)),
    ("POST", re.compile(r"^/v1/projects/[^/]+/studio/turns$"), Budget("runs", 10, 3600)),
    ("POST", re.compile(r"^/v1/projects/[^/]+/followups$"), Budget("runs", 10, 3600)),
    # One model call each, cents not dollars.
    ("POST", re.compile(r"^/v1/briefs$"), Budget("briefs", 30, 3600)),
    ("GET", re.compile(r"^/v1/projects/[^/]+/studio/suggestions$"), Budget("briefs", 30, 3600)),
    # Autocomplete while typing (debounced by the console), on the cheapest tier.
    ("POST", re.compile(r"^/v1/suggestions$"), Budget("suggest", 240, 3600)),
]
_READ = Budget("read", 240, 60)
_WRITE = Budget("write", 60, 60)
# Before sign-in: generous enough for a console page load (a few dozen
# requests), small enough that a junk-token flood stops at the door.
_PER_IP = Budget("ip", 600, 60)


def budget_for(method: str, path: str) -> Budget:
    for m, pattern, budget in _MODEL_CALLS:
        if (m is None or m == method) and pattern.match(path):
            return budget
    return _READ if method in ("GET", "HEAD") else _WRITE


class Window:
    """Sliding-window counters: the timestamps of recent hits, per key.

    Sliding rather than fixed so a client cannot spend a budget at 11:59 and
    again at 12:00. Memory is bounded by the limits themselves: a key holds at
    most `limit` timestamps.
    """

    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str, budget: Budget, now: float | None = None) -> float | None:
        """Count one request. None if it is allowed; otherwise how many seconds
        until the oldest hit in the window expires and one more would be."""
        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._hits[(budget.name, key)]
            while q and q[0] <= now - budget.window:
                q.popleft()
            if len(q) >= budget.limit:
                return max(1.0, q[0] + budget.window - now)
            q.append(now)
            return None

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


WINDOW = Window()


def too_many(budget: Budget, retry_after: float, detail: str) -> HTTPException:
    return HTTPException(429, detail, headers={
        "Retry-After": str(int(retry_after + 0.999)),
        # The IETF RateLimit header fields (draft), so a client can show "try
        # again in 40 s" without parsing prose.
        "RateLimit-Limit": str(budget.limit),
        "RateLimit-Remaining": "0",
        "RateLimit-Reset": str(int(retry_after + 0.999)),
    })


def check_ip(ip: str) -> None:
    wait = WINDOW.hit(ip, _PER_IP)
    if wait is not None:
        raise too_many(_PER_IP, wait, "too many requests from this address — slow down")


def check_user(sub: str, method: str, path: str) -> None:
    budget = budget_for(method, path)
    wait = WINDOW.hit(sub, budget)
    if wait is None:
        return
    what = {"runs": "runs and studio edits", "briefs": "model-written briefs and suggestions",
            "suggest": "autocomplete suggestions", "read": "requests", "write": "changes"}
    per = "hour" if budget.window >= 3600 else "minute"
    raise too_many(budget, wait, f"limit reached: {budget.limit} {what[budget.name]} per "
                                 f"{per} — try again in {int(wait + 0.999)} s")


# ── money ───────────────────────────────────────────────────────────────────

def daily_cap() -> float:
    """Dollars per user per rolling 24 hours. 0 turns the cap off."""
    try:
        return max(0.0, float(os.environ.get("SPARROW_DAILY_SPEND_USD", "15")))
    except ValueError:
        return 15.0


def is_uncapped(sub: str) -> bool:
    """The operator's own accounts: no per-user cap. Everyone's total still
    applies to them, since that one protects the bill."""
    names = os.environ.get("SPARROW_UNCAPPED_USERS", "").split(",")
    return sub in {n.strip() for n in names if n.strip()}


def total_daily_cap() -> float:
    """Dollars for everyone together per rolling 24 hours. 0 turns it off."""
    try:
        return max(0.0, float(os.environ.get("SPARROW_TOTAL_DAILY_SPEND_USD") or 50))
    except ValueError:
        return 50.0


# What one build is assumed to cost until it has: measured $6–10.
RESERVE = 10.0
# Three times a normal build. In flight, it only raises an alert — the build
# goes on. But a site that has cost this much and is STILL unfinished loses its
# exemption from the caps when it is next started: otherwise stopping and
# restarting one build in a loop would spend without limit.
COSTLY = 30.0


# What one edit is assumed to cost until it has: about the median, measured.
EDIT_RESERVE = 4.0
# How far past `edit_max` the gateway still answers, so the office can stop the
# edit cleanly (`api._Edit`) before the agent's calls start failing.
EDIT_GRACE = 3.0


def edit_max() -> float:
    """Dollars one edit may cost before it is stopped and undone. The dearest
    measured was under $9. 0 turns it off."""
    try:
        return max(0.0, float(os.environ.get("SPARROW_EDIT_MAX_USD") or 15))
    except ValueError:
        return 15.0


# Written by the office when a site's build is let start, and when its first
# version is ready. The gateway reads it too.
MARKS_FILE = "first-version.json"
# In the same file: when this site was carried on past a cap.
OVER_LIMIT = "over_limit_at"

# What the project's agent is working on now, written by the office and read by
# the gateway, which is another process: `run` (a build, no ceiling), `edit`, or
# `idle` after a run. Tokens outlive the work they were issued for, so the last
# two are held to the edit ceiling, counted from when they were written.
WORK_FILE = "agent-work.json"


def mark_work(project_dir: Path, kind: str) -> None:
    try:
        (project_dir / WORK_FILE).write_text(
            json.dumps({"kind": kind, "started_at": time.time()}), encoding="utf-8")
    except OSError:
        pass    # the office's own watch on the edit still holds


def capped_since(project_dir: Path) -> float | None:
    """From when the agent's spend counts towards the edit ceiling; None while
    a build is running, or for a project with no record."""
    try:
        work = json.loads((project_dir / WORK_FILE).read_text(encoding="utf-8"))
        return None if work["kind"] == "run" else float(work["started_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def site_marks(project_dir: Path) -> dict[str, float]:
    try:
        marks = json.loads((project_dir / MARKS_FILE).read_text(encoding="utf-8"))
        return marks if isinstance(marks, dict) else {}
    except (OSError, ValueError):
        return {}


def first_version_underway(project_dir: Path) -> bool:
    marks = site_marks(project_dir)
    return "started_at" in marks and "finished_at" not in marks


def max_parallel_runs() -> int:
    try:
        return max(1, int(os.environ.get("SPARROW_MAX_PARALLEL_RUNS", "1")))
    except ValueError:
        return 1


DAY = 24 * 3600


def spent_since(project_dirs: list[Path], since: float, spender: str | None = None) -> float:
    """What these projects' model calls cost since `since` (a Unix time), from
    their logs. Read from disk, not memory, so the cap survives a restart.
    With `spender`, only the calls made for that user (`telemetry.spending`):
    briefs and suggestions belong to no project and share one log.

    Image and video generation are not metered in dollars (OVERVIEW.md), so
    they do not count: this is the LLM spend, the part that scales with use.
    """
    total = 0.0
    for d in project_dirs:
        log = d / "logs" / "run.jsonl"
        try:
            lines = log.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"cost"' not in line:            # most lines are HTTP: skip unparsed
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            # The agent's summary line ("agent: 21 model call(s), …") copies the
            # cost of calls the gateway already logged. Every agent call is in
            # the gateway's usage log (`gateway_spent_since`), including the
            # studio turns no run log ever sees — so the agent is counted there,
            # once, and its summaries here are skipped.
            data = ev["data"] if isinstance(ev.get("data"), dict) else {}
            if "usage" in data or (spender is not None and data.get("spender") != spender):
                continue
            cost = ev.get("cost")
            if isinstance(cost, (int, float)) and cost > 0 and float(ev.get("ts", 0)) >= since:
                total += float(cost)
    return total


def gateway_spent_since(usage_log: Path, pids: set[str] | None, since: float) -> float:
    """What the studio agent's model calls cost these projects since `since`
    (`pids=None`: every project).

    Every agent call goes through the gateway, which records it in its own
    usage log (`gateway.USAGE_LOG`). Run logs see only a summary of the calls
    made during a pipeline build, and nothing of studio turns: on one real site
    they held $23.80 of the $31.57 the gateway had billed. So the agent is
    counted here, in full, and `spent_since` skips those summaries.
    """
    total = 0.0
    try:
        lines = usage_log.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0.0
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):        # a stray scalar line must not stop the count
            continue
        cost = row.get("cost")
        if ((pids is None or row.get("pid") in pids) and isinstance(cost, (int, float)) and cost > 0
                and float(row.get("ts", 0)) >= since):
            total += float(cost)
    return total


def check_spend(spent_today: float) -> None:
    cap = daily_cap()
    if cap and spent_today >= cap:
        raise HTTPException(429, f"You've reached your daily spending limit: ${spent_today:.2f} "
                                 f"of ${cap:.2f} in the last 24 hours. Your sites are safe, and "
                                 "you can start new work once earlier work is a day old.",
                            headers={"Retry-After": "3600"})


def check_total(spent_today: float, reserved: float) -> None:
    """Refuse new work once everyone's spend, plus what the builds in flight
    may still cost, reaches the cap. The figures are not the caller's business."""
    cap = total_daily_cap()
    if cap and spent_today + reserved >= cap:
        refuse_total()


def refuse_total() -> None:
    raise HTTPException(429, "Sparrow is at its limit for today, so new sites and edits are "
                             "paused. Your work is safe — please try again in a few hours.",
                        headers={"Retry-After": "3600"})


def refuse_media(kind: str, limit: int) -> None:
    raise HTTPException(429, f"You've reached your daily limit of {limit} generated {kind}{'' if limit == 1 else 's'}, so a "
                             "new site can't be started yet. Your sites are safe, and you can "
                             "still edit them. Try again once earlier work is a day old.",
                        headers={"Retry-After": "3600"})
