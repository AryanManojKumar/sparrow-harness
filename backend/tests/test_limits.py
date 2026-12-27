"""Rate limits and the spending cap.

The thing these protect is money: a signed-in builder starting $8–13 runs in
a loop. What they hold:

- a budget is a sliding window, refused with 429 + Retry-After when spent
- what a request costs depends on what it does (a run is not a GET)
- one run at a time per user, and attaching to your own run is free
- the daily caps, per user and for everyone, are read from the logs (so they
  survive a restart) and refuse NEW paid work; a site being built always finishes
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
    monkeypatch.delenv("SPARROW_TOTAL_DAILY_SPEND_USD", raising=False)
    monkeypatch.delenv("SPARROW_UNCAPPED_USERS", raising=False)
    from sparrow import gateway          # never this machine's real usage log
    monkeypatch.setattr(gateway, "USAGE_LOG", tmp_path / "no-usage-yet.jsonl")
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


def _stopped_build(client, api, tmp_path, pid):
    """A site let start, whose build stopped before its first version."""
    def build(run):
        run.stop_requested = True
        yield Event(Stage.BUILD, "progress", "section 1")
        yield Event(Stage.BUILD, "progress", "section 2")
    run = Run(pid, tmp_path, {Stage.BUILD: build})
    run.stage = Stage.BUILD
    api._RUNS[pid] = run
    assert client.post(f"/v1/projects/{pid}/runs").status_code == 202
    _wait_done(api, pid)
    assert "finished_at" not in api._site_marks(pid)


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
    assert r.status_code == 429 and "AI limit for today" in r.json()["detail"]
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
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_SPEND_USD", "0")
    _log_cost(tmp_path, "p1", 500.0)
    release = _held(api, tmp_path, "p1")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    release.set()
    _wait_done(api, "p1")


def test_a_build_that_crosses_every_cap_still_finishes(client, api, tmp_path, monkeypatch):
    """The owner's rule: a website being built never stops because of our cap."""
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_SPEND_USD", "15")
    _log_cost(tmp_path, "p1", 1.0)

    def build(run):
        for n in (1, 2, 3):
            _log_cost(tmp_path, "p1", 9.0)          # $28 by the end
            yield Event(Stage.BUILD, "progress", f"section {n}", cost=9.0)
    run = Run("p1", tmp_path, {Stage.BUILD: build})
    run.stage = Stage.BUILD
    api._RUNS["p1"] = run
    assert client.post("/v1/projects/p1/runs").status_code == 202
    live = _wait_done(api, "p1")
    messages = [e["message"] for e in live.history]
    assert "section 3" in messages
    assert not any(e["kind"] == "stopped" for e in live.history)


def test_a_half_built_site_may_continue_past_the_caps(client, api, tmp_path, monkeypatch):
    """One site is several runs — a pause, a stop, a restarted server."""
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _stopped_build(client, api, tmp_path, "p1")
    _log_cost(tmp_path, "p1", 18.0)
    release = _held(api, tmp_path, "p1")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    release.set()
    _wait_done(api, "p1")
    _held(api, tmp_path, "p2")
    assert client.post("/v1/projects/p2/runs").status_code == 429, "but not a second site"


def test_a_finished_first_version_is_new_work_again(client, api, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    release = _held(api, tmp_path, "p1")                 # BUILD, then on to DONE
    release.set()
    assert client.post("/v1/projects/p1/runs").status_code == 202
    _wait_done(api, "p1")
    assert "finished_at" in api._site_marks("p1")
    _log_cost(tmp_path, "p1", 18.0)
    _held(api, tmp_path, "p1")                           # sent back with a note
    assert client.post("/v1/projects/p1/runs").status_code == 429


def test_restarting_one_unfinished_build_forever_is_not_a_way_round(client, api, tmp_path,
                                                                    monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _stopped_build(client, api, tmp_path, "p1")
    _log_cost(tmp_path, "p1", limits.COSTLY + 1)
    _held(api, tmp_path, "p1")
    assert client.post("/v1/projects/p1/runs").status_code == 429


def test_everyones_spend_together_is_capped(client, api, tmp_path, monkeypatch):
    from sparrow import gateway
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_SPEND_USD", "50")
    usage = tmp_path / "gateway-usage.jsonl"
    usage.write_text(json.dumps({"ts": time.time(), "pid": "strangers", "cost": 51.0}) + "\n",
                     encoding="utf-8")
    monkeypatch.setattr(gateway, "USAGE_LOG", usage)
    _held(api, tmp_path, "p1")
    for r in (client.post("/v1/projects/p1/runs"),
              client.post("/v1/briefs", json={"prompt": "a bakery"})):
        assert r.status_code == 429 and "Today's AI limit is reached" in r.json()["detail"]
        assert "$" not in r.json()["detail"], "the total is the operator's business"


def test_an_uncapped_account_skips_its_own_cap_but_not_the_total(client, api, tmp_path,
                                                                monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_SPEND_USD", "50")
    _log_cost(tmp_path, "p1", 20.0)
    _held(api, tmp_path, "p1").set()
    monkeypatch.setenv("SPARROW_UNCAPPED_USERS", "google-oauth2|someone-else")
    assert client.post("/v1/projects/p1/runs").status_code == 429
    monkeypatch.setenv("SPARROW_UNCAPPED_USERS", "google-oauth2|someone-else, local|dev")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    _wait_done(api, "p1")
    _log_cost(tmp_path, "p1", 31.0)
    _held(api, tmp_path, "p2").set()
    assert client.post("/v1/projects/p2/runs").status_code == 429


def test_builds_in_progress_are_set_aside_from_the_total(client, api, tmp_path, monkeypatch):
    """$45 spent and one build running: $5 is not free, that build needs it."""
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "0")
    monkeypatch.setenv("SPARROW_MAX_PARALLEL_RUNS", "5")
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_SPEND_USD", "50")
    _log_cost(tmp_path, "p1", 39.0)
    release = _held(api, tmp_path, "p1")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    _log_cost(tmp_path, "p2", 2.0)                       # 41 spent + 10 set aside
    other = _held(api, tmp_path, "p2")
    assert client.post("/v1/projects/p2/runs").status_code == 429
    release.set()
    _wait_done(api, "p1")
    assert client.post("/v1/projects/p2/runs").status_code == 202, "p1 needed none of it"
    other.set()
    _wait_done(api, "p2")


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
    assert r.status_code == 429 and "AI limit for today" in r.json()["detail"]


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


# ── the month, and the provider's own limit ─────────────────────────────────

def test_a_month_has_its_own_cap(client, api, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "0")
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_SPEND_USD", "0")
    monkeypatch.setenv("SPARROW_MONTHLY_SPEND_USD", "100")
    begin, _ = limits.month()
    _log_cost(tmp_path, "p1", 500.0, age_seconds=time.time() - begin + 60)             # last month's
    _held(api, tmp_path, "p1").set()
    assert client.post("/v1/projects/p1/runs").status_code == 202
    _wait_done(api, "p1")
    _log_cost(tmp_path, "p1", 95.0)                             # 5 left, and a site needs 10
    _held(api, tmp_path, "p2").set()
    assert client.post("/v1/projects/p2/runs").status_code == 202, "nothing else is being built"
    _wait_done(api, "p2")
    _log_cost(tmp_path, "p1", 6.0)
    r = client.post("/v1/briefs", json={"prompt": "a bakery"})
    assert r.status_code == 429 and "This month's AI limit is reached" in r.json()["detail"]
    assert limits.month()[1] in r.json()["detail"] and "$" not in r.json()["detail"]


def test_the_next_month_is_named_across_the_year():
    from datetime import UTC, datetime
    at = datetime(2026, 12, 31, 23, 59, tzinfo=UTC).timestamp()
    assert limits.month(at) == (datetime(2026, 12, 1, tzinfo=UTC).timestamp(), "1 January")


@pytest.mark.parametrize("status, said, empty", [
    (429, "Error code: 429 - {'error': {'code': 'insufficient_quota'}}", True),
    (429, "You exceeded your current quota, please check your plan and billing details", True),
    (403, "Out of call volume quota. Quota will be replenished in 10 days", True),
    (403, "Token quota is exceeded. Try again in 12 days.", True),
    (403, "Access denied due to invalid subscription key", False),
    (429, "Token limit is exceeded. Try again in 5 seconds.", False),
    (402, "", True),
    (429, "Requests have exceeded token rate limit of your current pricing tier. For a quota "
          "increase visit https://aka.ms/oai/quotaincrease", False),
    (500, "insufficient_quota", False),
])
def test_an_empty_account_is_told_from_a_rate_limit(status, said, empty):
    assert limits.no_money(status, said) is empty


def test_when_the_provider_has_no_credit_people_are_told_so(client, api, tmp_path, monkeypatch):
    from sparrow import providers

    class Empty(Exception):
        status_code = 429

        def __str__(self):
            return "insufficient_quota"

    def refuse(*a, **k):
        raise Empty()
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    ai = providers.OpenAIProvider()
    monkeypatch.setattr(ai.client.chat.completions, "create", refuse)
    with pytest.raises(limits.AILimitReached):
        ai.complete(tier=providers.Tier.CHEAP, system="", user="", max_tokens=5)
    _held(api, tmp_path, "p1").set()
    for r in (client.post("/v1/projects/p1/runs"), client.post("/v1/briefs", json={"prompt": "a bakery"})):
        assert r.status_code == 429 and r.json()["detail"] == limits.OUT_OF_AI
    monkeypatch.setattr(limits, "OUT_FOR", 0.0)
    assert client.post("/v1/projects/p1/runs").status_code == 202, "tried again after a while"
    _wait_done(api, "p1")


def test_a_run_that_ends_for_want_of_credit_says_only_that(tmp_path, monkeypatch):
    from conftest import make_run
    run = make_run(tmp_path, {"hero": "x"})

    def step(_):
        limits.ran_out()
        raise RuntimeError("the agent did not produce a site that builds")
        yield
    run.steps = dict.fromkeys(type(run.stage), step)
    last = list(run.advance())[-1]
    assert last.kind == "failed" and last.message == limits.OUT_OF_AI
    assert "did not produce" in last.data["error"]


def test_the_gateway_notices_an_empty_account_too(monkeypatch):
    import asyncio
    import httpx
    from sparrow import gateway

    async def answer(up, payload):
        async def rest():
            return
            yield
        return httpx.Response(429, headers={"content-type": "application/json"},
                              request=httpx.Request("POST", "https://x")), said, rest()
    monkeypatch.setattr(gateway, "_open", answer)
    up = gateway.Upstream("https://x", {}, None, "m")
    said = b'{"error": {"message": "rate limit, retry in 5 seconds"}}'
    asyncio.run(gateway.open_with_failover(up, None, {}))
    assert not limits.is_out()
    said = b'{"error": {"code": "insufficient_quota"}}'
    asyncio.run(gateway.open_with_failover(up, None, {}))
    assert limits.is_out()


# ── every build, told ───────────────────────────────────────────────────────

def test_a_build_is_told_when_it_starts_and_once_when_it_is_ready(client, api, tmp_path, monkeypatch):
    from sparrow import alerts
    told = []
    monkeypatch.setattr(alerts, "deliver", lambda content, wait=False: told.append(content))
    release = _held(api, tmp_path, "p1")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    assert client.post("/v1/projects/p1/runs").status_code == 200, "attached to the same one"
    assert len(told) == 1 and "Build started: p1" in told[0]
    assert "started today: 1, in all: 1" in told[0] and "being built now: 1" in told[0]
    _log_cost(tmp_path, "p1", 6.5)
    release.set()
    _wait_done(api, "p1")
    api._RUNS["p1"].stage = Stage.GATE_PREVIEW
    for _ in range(2):              # its preview gate, and again after a change
        api._Live("p1", api._RUNS["p1"])._drive(api._RUNS["p1"])
    ready = [t for t in told if "Build finished: p1" in t]
    assert len(ready) == 1 and "$6.50 of AI" in ready[0] and "finished today: 1, in all: 1" in ready[0]


def test_a_build_its_owner_stops_is_told(client, api, tmp_path, monkeypatch):
    from sparrow import alerts
    told = []
    monkeypatch.setattr(alerts, "deliver", lambda content, wait=False: told.append(content))
    _stopped_build(client, api, tmp_path, "p1")
    assert ["started" in told[0], "Build stopped: p1" in told[1], len(told)] == [True, True, 2]


def test_a_message_that_breaks_does_not_break_the_build(client, api, tmp_path, monkeypatch):
    from sparrow import alerts

    def broken(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(alerts, "format_alert", broken)
    _held(api, tmp_path, "p1").set()
    assert client.post("/v1/projects/p1/runs").status_code == 202
    _wait_done(api, "p1")
