"""Whether this machine is needed right now, for the thing that switches it off
(`sleeper`), and whose turn it is to build.

A run lives in the office's memory, so a machine that sleeps during one loses it.
`activity` says what is running and how long since a person did anything. A tab
left open is not a person: only requests that change something count, and the
console's note that somebody moved (`POST /v1/activity`).
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from sparrow import db, rooms

FLAG = Path(__file__).resolve().parents[3] / "logs" / "closing.json"
_seen = time.monotonic()


def touch() -> None:
    global _seen
    _seen = time.monotonic()


def idle_seconds() -> float:
    return time.monotonic() - _seen


# ── closing ─────────────────────────────────────────────────────────────────
# Set by the sleeper before it switches off, so that nothing starts in between.

def close(why: str) -> None:
    FLAG.parent.mkdir(parents=True, exist_ok=True)
    FLAG.write_text(json.dumps({"why": why, "at": time.time()}), encoding="utf-8")


def reopen() -> None:
    FLAG.unlink(missing_ok=True)


def closing() -> str:
    """Why nothing new may start, or "". Old news is ignored: a switch-off that
    failed must not keep Sparrow shut."""
    try:
        said = json.loads(FLAG.read_text(encoding="utf-8"))
        fresh = time.time() - float(said["at"]) < 300
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return str(said.get("why") or "sleep") if fresh else ""


# ── the line ────────────────────────────────────────────────────────────────

def places() -> int:
    """Builds and edits at once, for everybody. 0: no limit. With rooms, never
    more than there may be rooms: whoever has a place then gets a room."""
    try:
        most = max(0, int(os.environ.get("SPARROW_MAX_BUILDS") or 0))
    except ValueError:
        most = 1            # a typo must not open it
    if rooms.on():
        return min(most, rooms.most()) if most else rooms.most()
    return most


class Queue:
    """First come, first served. A waiting job says where it is in the line.

    With a database the line is there, so a restart does not lose it and more
    than one office can share it. Without one, or when it stops answering, the
    line is in this process.
    """

    SAY_EVERY = 60.0

    def __init__(self) -> None:
        self._turn = threading.Condition()
        self._line: deque[object] = deque()
        self._building: set[object] = set()
        self._rows: dict[object, int] = {}      # job -> its row in the database

    def enter(self, me: object, say: Callable[[int], None], stopped: Callable[[], bool],
              what: tuple | None = None) -> bool:
        """Wait for a place. False if the job was stopped while it waited.
        `what`: (project, user, kind, attempt), for the database."""
        row = db.enqueue(*what) if what else None
        if row is not None:
            self._rows[me] = row
            took = self._enter_there(row, say, stopped)
            if took is not None:
                if not took:
                    self.leave(me, "stopped")
                return took
            db.started_here(row)
        if self._enter_here(me, say, stopped):
            return True
        self.leave(me, "stopped")
        return False

    def _enter_there(self, row: int, say, stopped) -> bool | None:
        """None: the database went away, so the line here decides."""
        said_at, said = 0.0, -1
        while True:
            if stopped():
                return False
            ahead = db.claim(row, places())
            if ahead is None:
                return None
            if ahead < 0:
                return True
            if ahead != said or time.monotonic() - said_at > self.SAY_EVERY:
                say(ahead)
                said, said_at = ahead, time.monotonic()
            time.sleep(1.0)

    def _enter_here(self, me: object, say, stopped) -> bool:
        with self._turn:
            self._line.append(me)
        said_at, said = 0.0, -1
        while True:
            with self._turn:
                ahead = self._line.index(me)
                room = not places() or len(self._building) < places()
                if stopped():
                    self._line.remove(me)
                    self._turn.notify_all()
                    return False
                if ahead == 0 and room:
                    self._line.popleft()
                    self._building.add(me)
                    self._turn.notify_all()
                    return True
            # Repeated, so that a run which waits is not taken for one that hangs.
            if ahead != said or time.monotonic() - said_at > self.SAY_EVERY:
                say(ahead)
                said, said_at = ahead, time.monotonic()
            with self._turn:
                self._turn.wait(1.0)

    def leave(self, me: object, status: str = "done", error: str = "") -> None:
        """Give the place back. Harmless when there was none, or twice."""
        row = self._rows.pop(me, None)
        if row is not None:
            db.finish(row, status, error)
        with self._turn:
            self._building.discard(me)
            self._turn.notify_all()


BUILDS = Queue()
