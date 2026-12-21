"""Rate limits and the spending cap.

The thing these protect is money: a signed-in builder starting $8–13 runs in
a loop. What they hold:

- a budget is a sliding window, refused with 429 + Retry-After when spent
- what a request costs depends on what it does (a run is not a GET)
- one run at a time per user, and attaching to your own run is free
- the daily cap is read from the project logs (so it survives a restart),
  refuses new paid work past it, and stops a run that crosses it mid-way
- the per-IP limit runs before the token is checked, and the forwarded client
  address is believed only from the console on the same machine
"""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from conftest import make_run
from sparrow import limits
from sparrow.orchestrator import Event, Run, Stage


@pytest.fixture
def api(tmp_path, monkeypatch):
    import sparrow.api as api
    for d in (api._RUNS, api._LIVE, api._LATEST):
        d.clear()
    api._ADVANCING.clear()
    for pid in ("p1", "p2"):
        make_run(tmp_path, {"hero": "x"}, pid=pid)
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    monkeypatch.delenv("SPARROW_DAILY_SPEND_USD", raising=False)
    yield api
    for live in list(api._LIVE.values()):
        live.run.stop_requested = True
    for d in (api._RUNS, api._LIVE, api._LATEST):
        d.clear()
    api._ADVANCING.clear()


@pytest.fixture
def client(api):
    return TestClient(api.app)


def _held(api, tmp_path, pid, steps=None):
    """A run on `pid` whose BUILD waits for the returned event."""
    release = threading.Event()

    def build(run):
        release.wait(10)
        for ev in (steps or [Event(Stage.BUILD, "progress", "built")]):
            yield ev

    run = Run(pid, tmp_path, {Stage.BUILD: build})
    run.stage = Stage.BUILD
    api._RUNS[pid] = run
    return release


def _wait_done(api, pid, timeout=10.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        live = api._LATEST.get(pid)
        if live is not None and live.done:
            return live
        time.sleep(0.02)
    raise AssertionError("the run never finished")


def _log_cost(tmp_path, pid, cost, age_seconds=0.0):
    log = tmp_path / "projects" / pid / "logs" / "run.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time() - age_seconds, "kind": "llm",
                            "message": "builder", "cost": cost}) + "\n")


# ── the window ────────────────────────────────────────────────────────────

def test_a_window_allows_its_limit_then_says_how_long_to_wait():
    w, b = limits.Window(), limits.Budget("t", 3, 60)
    assert [w.hit("u", b, now=100 + i) for i in range(3)] == [None, None, None]
    wait = w.hit("u", b, now=110)
    assert wait == pytest.approx(50)          # the first hit, at 100, expires at 160


def test_the_window_slides_rather_than_resetting_on_the_minute():
    w, b = limits.Window(), limits.Budget("t", 2, 60)
    w.hit("u", b, now=0)
    w.hit("u", b, now=30)
    assert w.hit("u", b, now=59) is not None, "both still inside the window"
    assert w.hit("u", b, now=61) is None, "the first has aged out"


def test_keys_and_budgets_are_counted_separately():
    w, b = limits.Window(), limits.Budget("t", 1, 60)
    assert w.hit("alice", b, now=0) is None
    assert w.hit("bob", b, now=0) is None
    assert w.hit("alice", limits.Budget("other", 1, 60), now=0) is None


@pytest.mark.parametrize("method,path,name", [
    ("POST", "/v1/projects/p1/runs", "runs"),
    ("POST", "/v1/projects/p1/studio/turns", "runs"),
    ("POST", "/v1/projects/p1/followups", "runs"),
    ("POST", "/v1/briefs", "briefs"),
    ("GET", "/v1/projects/p1/studio/suggestions", "briefs"),
    ("POST", "/v1/suggestions", "suggest"),
    ("GET", "/v1/projects", "read"),
    ("GET", "/v1/projects/p1/runs", "read"),
    ("PUT", "/v1/projects/p1/assets/hero-1", "write"),
])
def test_what_a_request_costs_follows_what_it_does(method, path, name):
    assert limits.budget_for(method, path).name == name


# ── per-user budgets over HTTP ────────────────────────────────────────────

def test_past_the_read_budget_is_a_429_with_retry_after(client, monkeypatch):
    monkeypatch.setattr(limits, "_READ", limits.Budget("read", 3, 60))
    for _ in range(3):
        assert client.get("/v1/projects").status_code == 200
    r = client.get("/v1/projects")
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1
    assert r.headers["ratelimit-remaining"] == "0"
    assert r.headers["content-type"].startswith("application/problem+json")
    assert "per minute" in r.json()["detail"]


def test_one_run_at_a_time_and_attaching_is_free(client, api, tmp_path):
    release = _held(api, tmp_path, "p1")
    first = client.post("/v1/projects/p1/runs")
    assert first.status_code == 202
    assert client.post("/v1/projects/p1/runs").status_code == 200, "attach, not a new run"

    _held(api, tmp_path, "p2")
    second = client.post("/v1/projects/p2/runs")
    assert second.status_code == 429
    assert "one run at a time" in second.json()["detail"] and "p1" in second.json()["detail"]

    release.set()
    _wait_done(api, "p1")
    assert client.post("/v1/projects/p2/runs").status_code == 202, "free again once p1 ends"


# ── the daily cap ─────────────────────────────────────────────────────────

def test_past_the_daily_cap_no_new_run_starts(client, api, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _log_cost(tmp_path, "p1", 9.0)
    _log_cost(tmp_path, "p2", 6.5)          # spend counts across the user's projects
    _held(api, tmp_path, "p1")
    r = client.post("/v1/projects/p1/runs")
    assert r.status_code == 429 and "daily spending limit" in r.json()["detail"]
    assert r.headers["retry-after"] == "3600"


def test_spend_older_than_a_day_does_not_count(client, api, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _log_cost(tmp_path, "p1", 40.0, age_seconds=25 * 3600)
    release = _held(api, tmp_path, "p1")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    release.set()
    _wait_done(api, "p1")


def test_a_cap_of_zero_turns_it_off(client, api, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "0")
    _log_cost(tmp_path, "p1", 500.0)
    release = _held(api, tmp_path, "p1")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    release.set()
    _wait_done(api, "p1")


def test_a_run_that_crosses_the_cap_is_stopped_at_its_next_event(client, api, tmp_path,
                                                                 monkeypatch):
    """Checked only at the start, a user at $10 of $15 could start a $13 run."""
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _log_cost(tmp_path, "p1", 10.0)
    release = _held(api, tmp_path, "p1", steps=[
        Event(Stage.BUILD, "progress", "section 1", cost=6.0),      # $16 — over
        Event(Stage.BUILD, "progress", "section 2", cost=6.0),      # must not happen
        Event(Stage.BUILD, "progress", "section 3", cost=6.0),
    ])
    assert client.post("/v1/projects/p1/runs").status_code == 202
    release.set()
    live = _wait_done(api, "p1")
    messages = [e["message"] for e in live.history]
    kinds = [e["kind"] for e in live.history]
    assert any("daily spending limit" in m for m in messages)
    assert kinds[-1] == "stopped"
    assert "section 3" not in messages


def test_the_agents_spend_through_the_gateway_counts_too(client, api, tmp_path, monkeypatch):
    """The studio agent's calls are logged by the gateway, not in the run log.
    Measured: $9.60 in the run log against $31.57 the gateway had billed."""
    import json as _json
    from sparrow import gateway
    usage = tmp_path / "gateway-usage.jsonl"
    rows = [{"ts": time.time(), "pid": "p1", "model": "m", "input": 1, "output": 1,
             "cached": 0, "cost": 9.0},
            {"ts": time.time(), "pid": "someone-elses", "model": "m", "input": 1,
             "output": 1, "cached": 0, "cost": 500.0},
            {"ts": time.time() - 2 * 86400, "pid": "p1", "model": "m", "input": 1,
             "output": 1, "cached": 0, "cost": 500.0}]
    usage.write_text("\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(gateway, "USAGE_LOG", usage)
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _log_cost(tmp_path, "p1", 7.0)                       # 7 run log + 9 gateway = 16 > 15
    r = client.post("/v1/projects/p1/studio/turns", json={"message": "add pricing"})
    assert r.status_code == 429 and "$16.00" in r.json()["detail"]


def test_an_agent_build_is_counted_once_not_twice(tmp_path):
    """A pipeline build logs a summary of its agent calls ('agent: …', with the
    cost) that the gateway has ALSO logged call by call. Counting both doubled
    the agent's spend."""
    import json as _json
    log = tmp_path / "projects" / "p1" / "logs" / "run.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("\n".join(_json.dumps(e) for e in [
        {"ts": time.time(), "kind": "llm", "cost": 1.0},                      # pipeline
        {"ts": time.time(), "kind": "stage", "message": "agent: 21 model call(s)",
         "cost": 4.9, "data": {"usage": {"calls": 21, "cost": 4.9}}},          # summary
    ]) + "\n", encoding="utf-8")
    usage = tmp_path / "gateway-usage.jsonl"
    usage.write_text(_json.dumps({"ts": time.time(), "pid": "p1", "cost": 4.9}) + "\n",
                     encoding="utf-8")
    since = time.time() - limits.DAY
    total = (limits.spent_since([log.parent.parent], since)
             + limits.gateway_spent_since(usage, {"p1"}, since))
    assert total == pytest.approx(5.9), "1.00 pipeline + 4.90 agent, the agent once"


def test_the_console_is_told_the_real_spend_studio_turns_included(client, api, tmp_path,
                                                                  monkeypatch):
    import json as _json
    from sparrow import gateway
    log = tmp_path / "projects" / "p1" / "logs" / "run.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(_json.dumps({"ts": time.time(), "kind": "llm", "cost": 1.0}) + "\n")
        f.write(_json.dumps({"ts": time.time(), "kind": "stage", "message": "agent: 3 calls",
                             "cost": 4.9, "data": {"usage": {"cost": 4.9}}}) + "\n")
    usage = tmp_path / "gateway-usage.jsonl"
    usage.write_text("\n".join(_json.dumps({"ts": time.time(), "pid": "p1", "cost": c})
                               for c in (4.9, 2.0)) + "\n", encoding="utf-8")   # build + a studio turn
    monkeypatch.setattr(gateway, "USAGE_LOG", usage)
    body = client.get("/v1/projects/p1").json()
    assert body["spent"] == pytest.approx(7.9)
    assert body["spent_breakdown"] == {"total": 7.9, "pipeline": 1.0, "agent": 6.9}


def test_gateway_spend_from_other_projects_and_older_days_is_left_out(tmp_path):
    import json as _json
    usage = tmp_path / "u.jsonl"
    now = time.time()
    usage.write_text("\n".join(_json.dumps(r) for r in [
        {"ts": now, "pid": "mine", "cost": 2.5},
        {"ts": now, "pid": "theirs", "cost": 100},
        {"ts": now - 3 * 86400, "pid": "mine", "cost": 100},
        "not json",
    ]) + "\n", encoding="utf-8")
    assert limits.gateway_spent_since(usage, {"mine"}, now - limits.DAY) == 2.5
    assert limits.gateway_spent_since(tmp_path / "missing.jsonl", {"mine"}, 0) == 0.0


def test_a_studio_turn_is_refused_past_the_cap(client, api, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "1")
    _log_cost(tmp_path, "p1", 2.0)
    r = client.post("/v1/projects/p1/studio/turns", json={"message": "add pricing"})
    assert r.status_code == 429 and "daily spending limit" in r.json()["detail"]


# ── per-IP, and who the client is ─────────────────────────────────────────

def _request(peer: str, header: str | None = None) -> Request:
    headers = [(b"x-sparrow-client-ip", header.encode())] if header else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers,
                    "client": (peer, 5000), "query_string": b""})


def test_the_forwarded_address_is_believed_only_from_the_console_on_this_box(api):
    assert api._client_ip(_request("127.0.0.1", "203.0.113.9")) == "203.0.113.9"
    assert api._client_ip(_request("::1", "203.0.113.9")) == "203.0.113.9"
    assert api._client_ip(_request("198.51.100.7", "203.0.113.9")) == "198.51.100.7", \
        "a caller reaching the office directly cannot choose its own address"
    assert api._client_ip(_request("127.0.0.1")) == "127.0.0.1"


def test_the_ip_limit_runs_before_the_token_is_checked(client, monkeypatch):
    """A junk-token flood should stop at a counter, not cost a signature check each."""
    monkeypatch.delenv("SPARROW_AUTH")
    monkeypatch.setenv("AUTH0_DOMAIN", "sparrow-test.eu.auth0.com")
    monkeypatch.setenv("AUTH0_AUDIENCE", "https://api.sparrow.test")
    monkeypatch.setattr(limits, "_PER_IP", limits.Budget("ip", 5, 60))
    codes = [client.get("/v1/projects", headers={"authorization": "Bearer junk"}).status_code
             for _ in range(7)]
    assert codes[:5] == [401] * 5 and codes[5:] == [429, 429]
