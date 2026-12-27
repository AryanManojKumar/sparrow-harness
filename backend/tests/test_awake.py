"""The machine sleeps when nobody needs it, and never during a build."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from sparrow import api, awake, sleeper


@pytest.fixture(autouse=True)
def apart(tmp_path, monkeypatch):
    monkeypatch.setattr(awake, "FLAG", tmp_path / "closing.json")
    monkeypatch.setattr(sleeper, "STATE", tmp_path / "sleeper.json")
    monkeypatch.setattr(sleeper, "STAY", tmp_path / "stay-awake")
    monkeypatch.setattr(sleeper, "SETTLE", 0)
    monkeypatch.setattr(sleeper, "load_dotenv", lambda *_: None)
    monkeypatch.setenv("SPARROW_SLEEP", "azure")
    monkeypatch.delenv("SPARROW_FRONT_URL", raising=False)


@pytest.fixture
def client():
    return TestClient(api.app, client=("127.0.0.1", 5000))


def test_only_people_count_as_activity(client, monkeypatch):
    monkeypatch.setattr(awake, "_seen", time.monotonic() - 1000)
    client.get("/v1/projects")
    client.get("/health")
    client.post("/v1/client-errors", json={"message": "x"})
    assert client.get("/activity").json() == {"busy": False, "idle_seconds": 1000}
    assert client.post("/v1/activity").status_code == 204
    assert client.get("/activity").json()["idle_seconds"] < 5


def test_a_run_and_an_edit_are_busy(client, monkeypatch):
    monkeypatch.setitem(api._LIVE, "p", SimpleNamespace(done=False))
    assert client.get("/activity").json()["busy"]
    monkeypatch.delitem(api._LIVE, "p")
    monkeypatch.setitem(api._EDITS, "p", object())
    assert client.get("/activity").json()["busy"]


def test_nobody_outside_can_ask():
    assert TestClient(api.app, client=("8.8.8.8", 5)).get("/activity").status_code == 404


@pytest.mark.parametrize("now,lost,over,sleeps", [
    ({"busy": False, "idle": 901}, 0, False, True),
    ({"busy": False, "idle": 100}, 0, False, False),
    ({"busy": True, "idle": 99999}, 0, False, False),
    ({"busy": True, "idle": 99999}, 0, True, False),        # hours used up: it still finishes
    ({"busy": False, "idle": 0}, 0, True, True),
    (None, 60, False, False),
    (None, 1801, False, True),
])
def test_when_it_sleeps(now, lost, over, sleeps):
    assert bool(sleeper.decide(now, lost, over, 900)) is sleeps


def run_with(monkeypatch, *looks, over=False):
    off, looks = [], iter(looks)
    monkeypatch.setattr(sleeper, "activity", lambda: next(looks))
    monkeypatch.setattr(sleeper, "pulse", lambda now: over)
    monkeypatch.setattr(sleeper, "deallocate", lambda: off.append(1))
    sleeper.main()
    return bool(off)


IDLE, BUSY = {"busy": False, "idle": 5000}, {"busy": True, "idle": 5000}


def test_a_build_that_starts_at_the_last_moment_keeps_it_on(monkeypatch):
    assert not run_with(monkeypatch, IDLE, BUSY)
    assert awake.closing() == ""


def test_it_switches_off_with_the_door_shut(monkeypatch, client):
    assert run_with(monkeypatch, IDLE, IDLE)
    assert awake.closing()
    with pytest.raises(api.HTTPException) as e:
        api._check_open()
    assert e.value.status_code == 503


def test_used_up_hours_let_the_build_finish_and_start_nothing_new(monkeypatch):
    assert not run_with(monkeypatch, BUSY, over=True)
    assert awake.closing()


def test_someone_working_on_the_server_keeps_it_on(monkeypatch):
    sleeper.STAY.touch()
    assert not run_with(monkeypatch, IDLE, IDLE)
    monkeypatch.setenv("SPARROW_SLEEP", "")
    sleeper.STAY.unlink()
    assert not run_with(monkeypatch, IDLE, IDLE)


def test_a_failed_switch_off_reopens_and_tells_someone(monkeypatch):
    told = []
    monkeypatch.setattr(sleeper.alerts, "notify", lambda *a: told.append(a))
    monkeypatch.setattr(sleeper, "activity", lambda: IDLE)

    def fails():
        raise OSError("no identity")
    monkeypatch.setattr(sleeper, "deallocate", fails)
    assert sleeper.main() == 1
    assert told and awake.closing() == ""


def test_builds_take_turns_in_order(monkeypatch):
    monkeypatch.setenv("SPARROW_MAX_BUILDS", "1")
    q, order, said = awake.Queue(), [], []
    gate = threading.Event()

    def build(name):
        assert q.enter(name, lambda n: said.append((name, n)), lambda: False)
        order.append(name)
        if name == "a":
            gate.wait(5)
        q.leave(name)
    ts = []
    for name in "abc":
        ts.append(threading.Thread(target=build, args=(name,)))
        ts[-1].start()
        time.sleep(0.1)
    assert order == ["a"]
    gate.set()
    [t.join(10) for t in ts]
    assert order == ["a", "b", "c"] and ("b", 0) in said and ("c", 1) in said


def test_a_stopped_run_leaves_the_line(monkeypatch):
    monkeypatch.setenv("SPARROW_MAX_BUILDS", "1")
    q = awake.Queue()
    assert q.enter("a", lambda n: None, lambda: False)
    assert not q.enter("b", lambda n: None, lambda: True)
    q.leave("a")
    assert q.enter("c", lambda n: None, lambda: False)


# ── edits wait in the same line ─────────────────────────────────────────────

class _Shop:
    """A workshop whose turn ends when the test says so."""
    url, go, begun = "", None, None

    def turn(self, pid, message, token):
        self.begun.append(pid)
        yield {"kind": "status", "text": "starting"}
        self.go[pid].wait(10)
        yield {"kind": "done", "reply": "ok"}

    def cancel(self, pid):
        return False


@pytest.fixture
def shop(tmp_path, monkeypatch):
    from conftest import make_run
    for pid in "abc":
        make_run(tmp_path, {"hero": "x"}, pid=pid)
    monkeypatch.setattr(_Shop, "go", {p: threading.Event() for p in "abc"})
    monkeypatch.setattr(_Shop, "begun", [])
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "_EDITS", {})
    monkeypatch.setattr(api, "_RUNS", {})
    monkeypatch.setattr(api, "Workshop", _Shop)
    monkeypatch.setattr(api, "_handover", lambda *a: None)
    monkeypatch.setattr(api.gateway, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api.gateway.TOKENS, "issue", lambda pid: "t")
    monkeypatch.setattr(awake, "BUILDS", awake.Queue())
    monkeypatch.setenv("SPARROW_MAX_BUILDS", "1")
    monkeypatch.setenv("SPARROW_MAX_PARALLEL_RUNS", "9")
    yield _Shop
    [e.set() for e in _Shop.go.values()]


def _edit(pid):
    return api._begin_edit(pid, api.auth.LOCAL).stream(None, "do it")


def _heard(response):
    """What the browser is sent, read as it would be, on a thread."""
    import asyncio
    import json
    got = []

    async def read():
        async for part in response.body_iterator:
            if part.startswith("data: "):
                got.append(json.loads(part[6:]))
    t = threading.Thread(target=lambda: asyncio.run(read()))
    t.start()
    return got, t


def test_an_edit_waits_its_turn_and_says_so(shop):
    first, t1 = _heard(_edit("a"))
    second, t2 = _heard(_edit("b"))
    time.sleep(0.3)
    assert shop.begun == ["a"]
    assert second == [{"kind": "status", "text": "waiting for a free place, you are next"}]
    shop.go["a"].set()
    shop.go["b"].set()
    t1.join(10), t2.join(10)
    assert shop.begun == ["a", "b"] and first[-1]["kind"] == second[-1]["kind"] == "done"
    assert not api._EDITS and not awake.BUILDS._building


def test_a_waiting_edit_can_be_stopped(shop, client):
    _heard(_edit("a"))
    waits, t = _heard(_edit("b"))
    assert client.delete("/v1/projects/b/runs/current").json()["agent_stopped"]
    t.join(10)
    assert waits[-1]["stopped"] and "b" not in api._EDITS and shop.begun == ["a"]


def test_a_refusal_is_still_an_answer_when_there_was_no_wait(shop, monkeypatch):
    def no(*a):
        raise api.WorkshopError(503, "Every workspace is in use")
    monkeypatch.setattr(api, "_handover", no)
    with pytest.raises(api.HTTPException) as e:
        _edit("a")
    assert e.value.status_code == 502 and not api._EDITS and not awake.BUILDS._building


def test_many_open_tabs_do_not_stop_the_office(shop, client):
    """Each listener held one of the 40 threads every request shares: found by
    the load test (deploy/load), where a page then took seconds."""
    import asyncio
    import queue

    async def go():
        lines = [queue.Queue() for _ in range(200)]
        tabs = [asyncio.create_task(anext(api._tail(q))) for q in lines]
        await asyncio.sleep(0.3)
        t = time.monotonic()
        await asyncio.wait_for(asyncio.to_thread(client.get, "/health"), 5)
        took = time.monotonic() - t
        [q.put({"kind": "status"}) for q in lines]
        assert all("status" in x for x in await asyncio.gather(*tabs))
        return took
    before = threading.active_count()
    assert asyncio.run(go()) < 2 and threading.active_count() < before + 40
