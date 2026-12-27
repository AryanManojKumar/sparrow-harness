"""The record in Postgres (`sparrow.db`), against a real one:

    docker run -d --name sparrow-test-db -p 127.0.0.1:55432:5432 \
        -e POSTGRES_PASSWORD=test-only -e POSTGRES_DB=sparrow_test postgres:15-alpine
    TEST_DATABASE_URL=postgresql://postgres:test-only@127.0.0.1:55432/sparrow_test pytest tests/test_db.py

Every test empties that database first, so it must be one made for this.
"""
from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from conftest import make_run
from sparrow import auth, awake, db, gateway, limits, media, rooms, telemetry
from sparrow.orchestrator import Stage

URL = os.environ.get("TEST_DATABASE_URL", "")
TABLES = "spending, imported, jobs, rooms, projects, users"
pytestmark = pytest.mark.skipif(not URL.rpartition("/")[2].startswith("sparrow_test"),
                                reason="TEST_DATABASE_URL names no test database")


@pytest.fixture
def base(tmp_path, monkeypatch):
    import psycopg
    db.stop()
    with psycopg.connect(URL) as c:
        c.execute(f"drop table if exists {TABLES}")
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setattr(db, "_loop", lambda on_left: None)      # rounds are made by hand here
    monkeypatch.setattr(gateway, "USAGE_LOG", tmp_path / "logs" / "gateway-usage.jsonl")
    (tmp_path / "projects").mkdir()
    yield tmp_path
    db.stop()


def rows(sql, *args):
    import psycopg
    with psycopg.connect(URL) as c:
        return c.execute(sql, args).fetchall()


def spend(pid, cost, **data):
    telemetry.emit(telemetry.Event(time.time(), "llm", "x", project=pid, cost=cost, data=data))


def count(root, since=0.0):
    dirs = [root / "projects" / p for p in ("a", "b", "_api")]
    return (round(limits.spent_since(dirs, since), 6), round(limits.spent_since(dirs[:1], since), 6),
            round(limits.spent_since(dirs[2:], since, spender="me"), 6),
            round(limits.gateway_spent_since(gateway.USAGE_LOG, None, since), 6),
            round(limits.gateway_spent_since(gateway.USAGE_LOG, {"a"}, since), 6),
            media.used(since), media.used(since, {"b"}))


def everything():
    spend("a", 1.5)
    spend("b", 2.25)
    spend("a", 9.0, usage={"calls": 3})             # a summary: the gateway counted it
    spend("_api", 0.5, spender="me")
    spend("_api", 0.25, spender="you")
    telemetry.log_http("GET", "/", 200, 1)
    gateway.record_usage("a", "m", {"prompt_tokens": 100_000, "completion_tokens": 2000})
    gateway.record_usage("b", "m", {"prompt_tokens": 50_000, "completion_tokens": 100})
    media.record("image", "a")
    media.record("image", "b")
    media.refund(media.record("video", "b"))


def test_the_database_counts_what_the_files_count(base):
    # Written before there was a database, in lines without a `ref`.
    everything()
    for f in base.rglob("*.jsonl"):
        f.write_text("".join(json.dumps({k: v for k, v in json.loads(x).items() if k != "ref"}) + "\n"
                             for x in f.read_text().splitlines()))
    files = count(base)
    assert not db.well() and files[0] == 4.5 and files[5] == {"image": 2, "video": 0}
    db.start(lambda left: None)
    assert db.well() and count(base) == files
    everything()                                    # and now as it happens
    n = rows("select count(*) from spending")
    there = count(base)
    assert there[0] == 9.0
    for _ in range(2):                              # the same lines, read again from the logs
        db._round(lambda left: None)
    db.stop()                                       # and by another office
    os.environ["SPARROW_OFFICE"] = "another"
    try:
        db.start(lambda left: None)
        assert rows("select count(*) from spending") == n and count(base) == there
    finally:
        del os.environ["SPARROW_OFFICE"]
    db.stop()
    assert count(base) == there                     # the files say the same
    soon = time.time() + 60
    db.start(lambda left: None)
    assert count(base, soon)[:5] == (0, 0, 0, 0, 0)


def test_an_outage_loses_nothing_and_stops_nothing(base, monkeypatch):
    told = []
    from sparrow import alerts
    monkeypatch.setattr(alerts, "notify", lambda *a: told.append(a))
    db.start(lambda left: None)
    spend("a", 1.0)
    db._pool.close()
    spend("a", 2.0)
    assert not db.well() and len(told) == 1 and URL not in str(told)
    assert limits.spent_since([base / "projects" / "a"], 0.0) == 3.0        # from the files
    db._pool = None                                                          # it is back
    db._round(lambda left: None)
    assert db.well() and db.total("pipeline", 0.0, ["a"]) == 3.0


def test_whose_projects(base):
    for pid, owner, shared in (("a", "me", False), ("b", "you", False), ("c", "you", True)):
        make_run(base, {"hero": "x"}, pid=pid)
        auth.write_access(base / "projects" / pid, owner, shared)
    db.start(lambda left: None)
    assert db.project_ids("me") == {"a"} and db.project_ids("me", shared=True) == {"a", "c"}
    assert db.project_ids("' or true --") == set()
    auth.write_access(base / "projects" / "c", "you", False)
    db.project(base / "projects" / "c")
    assert db.project_ids("me", shared=True) == {"a"}


def test_two_offices_and_many_people_never_pass_the_limit(base, monkeypatch):
    monkeypatch.setenv("SPARROW_MAX_BUILDS", "3")
    db.start(lambda left: None)
    offices, now, most, began = [awake.Queue(), awake.Queue()], set(), [0], []
    guard = threading.Lock()

    def job(i):
        q = offices[i % 2]
        assert q.enter(i, lambda n: None, lambda: False, (f"p{i}", "me", "edit" if i % 3 else "build"))
        with guard:
            now.add(i)
            began.append(i)
            most[0] = max(most[0], len(now))
        time.sleep(0.05)
        with guard:
            now.discard(i)
        q.leave(i)
    ts = [threading.Thread(target=job, args=(i,)) for i in range(12)]
    for t in ts:
        t.start()
        time.sleep(0.03)
    [t.join(40) for t in ts]
    assert len(began) == 12 and most[0] <= 3 and db.well()
    assert rows("select status, count(*) from jobs group by 1") == [("done", 12)]


def test_the_line_goes_on_here_when_the_database_stops(base, monkeypatch):
    monkeypatch.setenv("SPARROW_MAX_BUILDS", "1")
    db.start(lambda left: None)
    q, got = awake.Queue(), []
    assert q.enter("a", lambda n: None, lambda: False, ("a", "me", "build"))
    t = threading.Thread(target=lambda: got.append(
        q.enter("b", lambda n: None, lambda: False, ("b", "me", "build"))))
    t.start()
    time.sleep(0.3)
    assert not got
    db._pool.close()
    t.join(15)
    assert got == [True]
    q.leave("a")
    q.leave("b", "failed", "why")
    db._pool = None
    left = []
    db._round(left.extend)
    assert not left
    assert rows("select project_id, status, error from jobs order by id") == [
        ("a", "done", None), ("b", "failed", "why")]


def test_the_last_room_goes_to_one(base):
    db.start(lambda left: None)
    got, go = [], threading.Barrier(8)

    def ask(i):
        go.wait()
        got.append(db.room_opens(f"p{i}", 3))
    ts = [threading.Thread(target=ask, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(got) == [False] * 5 + [True] * 3
    pid = rows("select project_id from rooms limit 1")[0][0]
    assert db.room_opens(pid, 3)                    # its own does not count against it
    db.rooms_are([pid])
    assert rows("select count(*) from rooms where closed_at is null") == [(1,)]
    db.room_closed(pid)
    assert rows("select count(*) from rooms where closed_at is null") == [(0,)]


def test_a_restart_keeps_the_line(base, monkeypatch):
    import sparrow.api as api
    for pid in ("ran", "waited", "twice", "old", "gate", "edit"):
        make_run(base, {"hero": "x"}, pid=pid)
    monkeypatch.setattr(api, "PROJECTS", base / "projects")
    monkeypatch.setattr(api, "ROOT", base)
    monkeypatch.setattr(api, "_RUNS", {})
    began = []
    monkeypatch.setattr(api, "_Live", lambda pid, run, user, attempt: SimpleNamespace(
        start=lambda: began.append((pid, user, attempt))))
    db.start(lambda left: None)
    for pid, kind, attempt, runs in (("ran", "build", 1, True), ("waited", "build", 1, False),
                                     ("twice", "build", 2, True), ("old", "build", 1, True),
                                     ("gate", "build", 1, True), ("edit", "edit", 1, True)):
        job = db.enqueue(pid, "me", kind, attempt)
        if runs:
            assert db.claim(job, 0) == (-1 if pid == "ran" else 1) or pid != "ran"
            db._do(lambda c: c.execute("update jobs set status = 'running', started_at = now() where id = %s", (job,)))
    db._do(lambda c: c.execute("update jobs set created_at = now() - interval '9 hours' where project_id = 'old'"))
    db._round(api._carry_on)
    assert not began                                # they are ours and alive
    api._run_for("gate").pending = SimpleNamespace(gate=Stage.GATE_DESIGN)
    db.stop()                                       # the office is started again
    db.start(api._carry_on)
    assert began == [("ran", "me", 2), ("waited", "me", 1)]
    assert rows("select distinct status from jobs") == [("interrupted",)]


def test_rooms_are_recorded(base, monkeypatch):
    monkeypatch.setenv("SPARROW_ROOMS", "docker")
    monkeypatch.setenv("SPARROW_ROOM_LLM_URL", "http://127.0.0.1:1/llm/v1")
    monkeypatch.setenv("SPARROW_MAX_ROOMS", "1")
    monkeypatch.setattr(rooms, "HOME", base / "rooms")
    monkeypatch.setattr(rooms, "_answers", lambda room, timeout=5: True)
    monkeypatch.setattr(rooms, "_driver", SimpleNamespace(
        start=lambda name, settings: "http://127.0.0.1:1", stop=lambda name: None, names=set))
    db.start(lambda left: None)
    db.room_opens("ghost", 1)                       # closed while the database was away
    rooms.enter("a")
    assert rows("select project_id from rooms where closed_at is null") == [("a",)]
    rooms.close("a", whatever=True)
    assert rows("select count(*) from rooms where closed_at is null") == [(0,)]
