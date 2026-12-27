"""The record of who made what, who waits, which rooms are open and what it cost,
in Postgres. On when DATABASE_URL is set; without it Sparrow keeps to its files.

Two rules keep a build from ever stopping because of the database:

- The files stay. Each line of spending is also in a log on this machine, and a
  project is still a folder. What a database call misses, `sync` adds later from
  those files; each line carries a `ref`, so nothing is counted twice.
- No function here raises. When the database does not answer, each returns None,
  which means "ask the files", and it is left alone until `_loop` finds it well.

Websites, pictures and passwords are not in here, and neither is a room's token.
The workshop never gets the address of this database.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEMA = """
create table if not exists users (
    id          text primary key,
    created_at  timestamptz not null default now()
);
create table if not exists projects (
    id          text primary key,
    user_id     text references users,
    name        text not null default '',
    stage       text not null default 'brief',
    public_read boolean not null default false,
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now()
);
create index if not exists projects_by_user on projects (user_id);
create table if not exists jobs (
    id          bigint generated always as identity primary key,
    project_id  text not null,
    user_id     text not null references users,
    kind        text not null check (kind in ('build', 'edit')),
    status      text not null default 'waiting'
                check (status in ('waiting', 'running', 'done', 'failed', 'stopped', 'interrupted')),
    attempt     int not null default 1,
    office      text not null,
    error       text,
    created_at  timestamptz not null default now(),
    started_at  timestamptz,
    finished_at timestamptz
);
create index if not exists jobs_open on jobs (id) where status in ('waiting', 'running');
create table if not exists rooms (
    id          bigint generated always as identity primary key,
    project_id  text not null,
    office      text not null,
    opened_at   timestamptz not null default now(),
    closed_at   timestamptz
);
create unique index if not exists rooms_open on rooms (project_id) where closed_at is null;
create table if not exists spending (
    ref         text primary key,
    at          timestamptz not null,
    project_id  text not null,
    user_id     text,
    service     text not null check (service in ('pipeline', 'agent', 'image', 'video')),
    cost        numeric(12, 6) not null default 0,
    n           int not null default 1
);
create index if not exists spending_by_time on spending (at);
create index if not exists spending_by_project on spending (project_id, at);
create table if not exists imported (
    office      text not null,
    file        text not null,
    bytes       bigint not null,
    primary key (office, file)
);
"""
# Names for Postgres's own locks: one claim at a time, whoever asks.
_SETUP, _QUEUE, _ROOMS = 7201, 7202, 7203
SYNC_EVERY = 60.0
RETRY_EVERY = 15.0

_pool: Any = None
_well = False
_said = ""
_mine: dict[int, tuple[str, str]] = {}      # jobs of this process: id -> (status, error)
_lock = threading.Lock()
_down = threading.Event()                  # wakes `_loop` out of its long sleep
_line = threading.Lock()                   # `_mine` and the rows it stands for


def configured() -> str:
    return (os.environ.get("DATABASE_URL") or "").strip()


def well() -> bool:
    return _well


def office() -> str:
    """Which office wrote a row, so that one never tidies up after another."""
    return (os.environ.get("SPARROW_OFFICE") or socket.gethostname())[:100]


# ── the connection ──────────────────────────────────────────────────────────

def _connect() -> None:
    global _pool
    if _pool is None:
        from psycopg_pool import ConnectionPool
        _pool = ConnectionPool(
            configured(), min_size=1, max_size=5, timeout=4, open=True,
            # Left alone the pool tries again ever more rarely, for five minutes.
            # `_loop` asks every 15 seconds, and each ask makes it try afresh.
            reconnect_timeout=3,
            # A connection cut while nobody used it is replaced, not an outage.
            check=ConnectionPool.check_connection,
            kwargs={"connect_timeout": 4, "application_name": "sparrow",
                    "options": "-c statement_timeout=15000 -c lock_timeout=5000"})
        atexit.register(_pool.close)        # or its threads hold up the exit for 20 s


def _fell(e: Exception) -> None:
    """The type only: the text of a connection error can hold the address."""
    global _well, _said
    _well = False
    _down.set()
    if _said != type(e).__name__:
        _said = type(e).__name__
        from sparrow import alerts
        print(f"database: {_said}; carrying on from the files", flush=True)
        alerts.notify("database", "The database does not answer",
                      f"{_said}. Sparrow carries on from its files and catches up by itself.")


def _do(work: Callable[[Any], Any], anyway: bool = False) -> Any:
    """`work(connection)` in one transaction; None if there is no database now."""
    if not configured() or not (_well or anyway):
        return None
    try:
        with _lock:
            _connect()
        with _pool.connection() as c:
            return work(c)
    except Exception as e:  # noqa: BLE001 — never the reason that work stops
        _fell(e)
        return None


def start(on_left: Callable[[list[dict]], None] | None = None) -> None:
    """Connect, and keep the record complete. The office gives `on_left`, which is
    told of the jobs a previous life of it left behind. The gateway gives nothing
    and only writes: what it misses the office adds from the log they share."""
    if not configured():
        return
    _round(on_left)
    threading.Thread(target=_loop, args=(on_left,), name="database", daemon=True).start()


def _loop(on_left) -> None:
    while True:
        if _well:
            _down.wait(SYNC_EVERY)
        if not _well:
            time.sleep(RETRY_EVERY)
        _down.clear()
        _round(on_left)


def _round(on_left) -> None:
    global _well, _said
    if on_left is None:
        ok = _do(_setup, anyway=True)       # it may be up before the office is, on a new database
        left = None
    else:
        ok = _do(_setup, anyway=True) and _do(_sync, anyway=True)
        with _line:
            left = _do(_left_behind, anyway=True) if ok else None
    if ok:
        if _said:
            print("database: answers again", flush=True)
        _well, _said = True, ""
    if left:
        on_left(left)


def _setup(c) -> bool:
    c.execute("select pg_advisory_xact_lock(%s)", (_SETUP,))
    c.execute(SCHEMA)
    return True


def stop() -> None:
    """For tests."""
    global _pool, _well, _said
    if _pool is not None:
        _pool.close()
    _pool, _well, _said = None, False, ""
    _mine.clear()


# ── catching up from the files ──────────────────────────────────────────────

def _root() -> Path:
    from sparrow import telemetry
    return telemetry.ROOT


def _sync(c) -> bool:
    root = _root()
    c.execute("select pg_advisory_xact_lock(%s)", (_SETUP,))
    done = dict(c.execute("select file, bytes from imported where office = %s", (office(),)).fetchall())
    logs = [(root / "logs" / "gateway-usage.jsonl", "agent", ""),
            (root / "logs" / "media-usage.jsonl", "media", "")]
    logs += [(f, "pipeline", f.parent.parent.name) for f in root.glob("projects/*/logs/run.jsonl")]
    for path, source, pid in logs:
        name = path.relative_to(root).as_posix()
        try:
            size, begin = path.stat().st_size, done.get(name, 0)
            if size == begin:
                continue
            begin = begin if size > begin else 0        # a shorter file is another file
            with path.open("rb") as f:
                f.seek(begin)
                data = f.read()
        except OSError:
            continue
        data = data[:data.rfind(b"\n") + 1]             # a line still being written waits
        rows, at = [], begin
        for line in data.split(b"\n")[:-1]:
            row = _spending_row(source, pid, line, f"{name}:{at}")
            at += len(line) + 1
            if row:
                rows.append(row)
        if rows:
            with c.cursor() as cur:
                cur.executemany(_INSERT, rows)
        c.execute("insert into imported values (%s, %s, %s) on conflict (office, file) "
                  "do update set bytes = excluded.bytes", (office(), name, at))
    for d in root.glob("projects/*/blackboard.json"):
        with contextlib.suppress(OSError, ValueError):
            _put_project(c, d.parent)
    for job, (status, error) in list(_mine.items()):
        if status != "waiting":
            _put_status(c, job, status, error)
        if status not in ("waiting", "running"):
            _mine.pop(job, None)
    return True


# ── spending ────────────────────────────────────────────────────────────────

_INSERT = ("insert into spending (ref, at, project_id, user_id, service, cost, n) values "
           "(%s, to_timestamp(%s), %s, %s, %s, %s, %s) on conflict (ref) do nothing")


def new_ref() -> str:
    return uuid.uuid4().hex


def _spending_row(source: str, pid: str, line: bytes, ref: str) -> tuple | None:
    """A log line as a row; None when it is no spending. The rules are those of
    `limits.spent_since`, `limits.gateway_spent_since` and `media.used`."""
    try:
        ev = json.loads(line)
        ref = str(ev.get("ref") or ref)
        at = float(ev["ts"])
        if source == "media":
            if ev["kind"] not in ("image", "video"):
                return None
            return (ref, at, str(ev["pid"]), None, ev["kind"], 0, int(ev["n"]))
        cost = ev.get("cost")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not cost > 0:
            return None
        data = ev["data"] if isinstance(ev.get("data"), dict) else {}
        if "usage" in data:             # a summary of calls the gateway has counted
            return None
        return (ref, at, pid or str(ev["pid"]), data.get("spender"), source, cost, 1)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def spent(source: str, line: str, pid: str = "") -> None:
    """One line of a log, before it is written there. It must carry a `ref`."""
    if _well and (row := _spending_row(source, pid, line.encode(), "")) and row[0]:
        _do(lambda c: c.execute(_INSERT, row))


def total(service: str, since: float, pids: list[str] | None = None,
          user: str | None = None) -> float | None:
    """Dollars since a Unix time, for these projects or (None) all of them."""
    def ask(c):
        return float(c.execute(
            "select coalesce(sum(cost), 0) from spending where service = %s "
            "and at >= to_timestamp(%s) and (%s::text[] is null or project_id = any(%s)) "
            "and (%s::text is null or user_id = %s)",
            (service, since, pids, pids, user, user)).fetchone()[0])
    return _do(ask)


def made(since: float, pids: list[str] | None = None) -> dict[str, int] | None:
    """Images and videos since a Unix time."""
    def ask(c):
        return {k: int(n) for k, n in c.execute(
            "select service, sum(n) from spending where service in ('image', 'video') "
            "and at >= to_timestamp(%s) and (%s::text[] is null or project_id = any(%s)) "
            "group by service", (since, pids, pids))}
    return _do(ask)


# ── projects ────────────────────────────────────────────────────────────────

def _user(c, sub: str) -> None:
    c.execute("insert into users (id) values (%s) on conflict do nothing", (sub,))


def _put_project(c, d: Path) -> None:
    from sparrow import auth
    board = d / "blackboard.json"
    bb = json.loads(board.read_text(encoding="utf-8"))
    brief = bb.get("brief") or {}
    access = auth.read_access(d)
    if access["owner"]:
        _user(c, access["owner"])
    c.execute(
        "insert into projects (id, user_id, name, stage, public_read, created_at, updated_at) "
        "values (%s, %s, %s, %s, %s, to_timestamp(%s), to_timestamp(%s)) on conflict (id) do update "
        "set user_id = excluded.user_id, name = excluded.name, stage = excluded.stage, "
        "public_read = excluded.public_read, updated_at = excluded.updated_at",
        (d.name, access["owner"], str(brief.get("product_name") or brief.get("offering") or "")[:200],
         str(bb.get("stage") or "brief"), access["public_read"],
         min(board.stat().st_ctime, board.stat().st_mtime), board.stat().st_mtime))


def project(d: Path) -> None:
    """Record a project as its folder has it now."""
    if _well:
        def put(c):
            with contextlib.suppress(OSError, ValueError):
                _put_project(c, d)
        _do(put)


def project_ids(user: str, shared: bool = False) -> set[str] | None:
    """The projects of one person, and with `shared` those anybody may look at.
    Where to look, not whether they may: the folder's own record decides that."""
    return _do(lambda c: {r[0] for r in c.execute(
        "select id from projects where user_id = %s or (%s and public_read)", (user, shared))})


# ── the line ────────────────────────────────────────────────────────────────

def enqueue(pid: str, user: str, kind: str, attempt: int = 1) -> int | None:
    def put(c):
        _user(c, user)
        job = c.execute("insert into jobs (project_id, user_id, kind, attempt, office) "
                        "values (%s, %s, %s, %s, %s) returning id",
                        (pid, user, kind, attempt, office())).fetchone()[0]
        _mine[job] = ("waiting", "")
        return job
    with _line:         # or `_left_behind` could see the row and not know whose it is
        return _do(put)


def claim(job: int, places: int) -> int | None:
    """-1: it is this job's turn and it now runs. Otherwise how many are ahead of
    it. None: no answer. Every claim holds one lock, so two offices, or two people
    at the same moment, cannot both take the last place."""
    def ask(c):
        c.execute("select pg_advisory_xact_lock(%s)", (_QUEUE,))
        ahead, running = c.execute(
            "select count(*) filter (where status = 'waiting' and id < %s), "
            "count(*) filter (where status = 'running') from jobs "
            "where status in ('waiting', 'running')", (job,)).fetchone()
        if ahead or (places and running >= places):
            return ahead
        c.execute("update jobs set status = 'running', started_at = now() where id = %s", (job,))
        return -1
    said = _do(ask)
    if said == -1:
        _mine[job] = ("running", "")
    return said


def _put_status(c, job: int, status: str, error: str) -> None:
    c.execute("update jobs set status = %s, error = nullif(%s, ''), "
              "finished_at = case when %s = 'running' then null else coalesce(finished_at, now()) end "
              "where id = %s and status in ('waiting', 'running')", (status, error[:500], status, job))


def finish(job: int, status: str, error: str = "") -> None:
    _mine[job] = (status, error)            # `_sync` writes it if this does not get through
    if _do(lambda c: _put_status(c, job, status, error) or True):
        _mine.pop(job, None)


def started_here(job: int) -> None:
    """It went ahead on this machine's own line, while the database was away."""
    _mine[job] = ("running", "")


def _left_behind(c) -> list[dict]:
    """Jobs of this office that no thread of it is working on: it was restarted."""
    rows = c.execute(
        "update jobs set status = 'interrupted', finished_at = now() where office = %s "
        "and status in ('waiting', 'running') and not (id = any(%s)) returning id, project_id, "
        "user_id, kind, attempt, started_at is not null, extract(epoch from now() - created_at)",
        (office(), list(_mine))).fetchall()
    keys = ("id", "project_id", "user_id", "kind", "attempt", "started", "age")
    return sorted((dict(zip(keys, r)) for r in rows), key=lambda r: r["id"])


# ── rooms ───────────────────────────────────────────────────────────────────

def room_opens(pid: str, most: int) -> bool | None:
    """Take a place for a room. False: every place is taken."""
    def ask(c):
        c.execute("select pg_advisory_xact_lock(%s)", (_ROOMS,))
        if c.execute("select count(*) from rooms where closed_at is null and project_id <> %s",
                     (pid,)).fetchone()[0] >= most:
            return False
        c.execute("insert into rooms (project_id, office) values (%s, %s) "
                  "on conflict (project_id) where closed_at is null do nothing", (pid, office()))
        return True
    return _do(ask)


def room_closed(pid: str) -> None:
    _do(lambda c: c.execute("update rooms set closed_at = now() where project_id = %s "
                            "and closed_at is null", (pid,)))


def rooms_are(pids: list[str]) -> None:
    """Put the record right: these are the rooms this office has open."""
    _do(lambda c: c.execute("update rooms set closed_at = now() where office = %s "
                            "and closed_at is null and not (project_id = any(%s))", (office(), pids)))
