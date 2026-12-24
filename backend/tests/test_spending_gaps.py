"""The ways past the daily caps that were found, each held shut.

- a half-built site may be finished past the caps, but only one a day per user
- one edit at a time per user; it finishes even when it crosses the cap, and it
  is still running when nobody is listening
- an edit has a ceiling of its own, held by the office (a clean undo) and by the
  gateway (for an agent that ignores the office); a build has none
- a model call is counted whoever it was for and however it ended
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace as N

import httpx
import pytest
from fastapi.testclient import TestClient

from sparrow import auth, gateway, limits, providers, telemetry
from test_limits import _held, _log_cost, _stopped_build, _wait_done, api, client  # noqa: F401


@pytest.fixture(autouse=True)
def fresh(api, monkeypatch):  # noqa: F811
    api._EDITS.clear()
    api._PAST_CAP.clear()
    gateway._in_air.clear()
    monkeypatch.delenv("SPARROW_EDIT_MAX_USD", raising=False)
    monkeypatch.delenv("SPARROW_MAX_PARALLEL_RUNS", raising=False)
    yield
    api._EDITS.clear()


def _until(ok, timeout=5.0):
    t0 = time.monotonic()
    while not ok():
        assert time.monotonic() - t0 < timeout, "never happened"
        time.sleep(0.01)


# ── half-built sites ──────────────────────────────────────────────────────

def _start(client, api, tmp_path, pid):  # noqa: F811
    """Start (or carry on) a build that stops again before its first version."""
    release = _held(api, tmp_path, pid)
    r = client.post(f"/v1/projects/{pid}/runs")
    if r.status_code == 202:
        api._RUNS[pid].stop_requested = True
        release.set()
        _wait_done(api, pid)
    return r


def test_only_one_half_built_site_a_day_goes_past_the_cap(client, api, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _stopped_build(client, api, tmp_path, "p1")
    _stopped_build(client, api, tmp_path, "p2")
    _log_cost(tmp_path, "p1", 16.0)

    assert _start(client, api, tmp_path, "p1").status_code == 202
    assert _start(client, api, tmp_path, "p1").status_code == 202, "the same one, again"
    r = _start(client, api, tmp_path, "p2")
    assert r.status_code == 429
    assert "One unfinished site a day" in r.json()["detail"], "says why this one waits"


def test_the_one_site_is_used_up_only_by_going_past_a_cap(client, api, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _stopped_build(client, api, tmp_path, "p1")
    assert _start(client, api, tmp_path, "p1").status_code == 202
    assert limits.OVER_LIMIT not in api._site_marks("p1")


def test_a_day_later_another_site_may_go(client, api, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _stopped_build(client, api, tmp_path, "p1")
    _stopped_build(client, api, tmp_path, "p2")
    marks = tmp_path / "projects" / "p1" / limits.MARKS_FILE
    marks.write_text(json.dumps({**api._site_marks("p1"),
                                 limits.OVER_LIMIT: time.time() - limits.DAY - 60}))
    _log_cost(tmp_path, "p2", 16.0)
    assert _start(client, api, tmp_path, "p2").status_code == 202


# ── edits ─────────────────────────────────────────────────────────────────

class FakeWorkshop:
    """A turn that says it started, waits, and then ends as the test decides."""

    def __init__(self):
        self.release = threading.Event()
        self.cancelled = []
        self.last = {"kind": "done", "reply": "ok", "changed": ["a"], "reverted": False}

    def turn(self, pid, message, token, **kw):
        yield {"kind": "status", "text": "starting"}
        self.release.wait(10)
        yield self.last

    def cancel(self, pid):
        self.cancelled.append(pid)
        self.last = {"kind": "error", "stopped": True, "text": "stopped on request"}
        self.release.set()
        return True


@pytest.fixture
def shop(api, monkeypatch, tmp_path):  # noqa: F811
    ws = FakeWorkshop()
    monkeypatch.setenv("GATEWAY_SECRET", "x" * 40)
    monkeypatch.setattr(api, "_workshop", lambda: ws)
    monkeypatch.setattr(api, "_handover", lambda *a: None)
    monkeypatch.setattr(api, "_studio_ready", lambda pid: N(dir=tmp_path / "projects" / pid))
    monkeypatch.setattr(gateway, "site_changed", lambda pid: None)
    yield ws
    ws.release.set()


def _edit(api, pid, user=auth.LOCAL):  # noqa: F811
    """Start an edit whose listener has gone away before reading a thing."""
    return api._begin_edit(pid, user).stream(None, "add a page")


def test_a_second_edit_waits_for_the_first(client, api, shop):  # noqa: F811
    _edit(api, "p1")
    second = client.post("/v1/projects/p2/studio/turns", json={"message": "hi"})
    assert second.status_code == 429 and "already have an edit running" in second.json()["detail"]
    same = client.post("/v1/projects/p1/studio/turns", json={"message": "hi"})
    assert same.status_code == 409

    shop.release.set()                       # nobody ever read the first one's events
    _until(lambda: not api._EDITS)
    r = client.post("/v1/projects/p2/studio/turns", json={"message": "hi"})
    assert r.status_code == 200 and '"kind": "done"' in r.text


def test_an_edit_that_crosses_the_cap_finishes_and_the_next_is_refused(client, api, shop,  # noqa: F811
                                                                       tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _log_cost(tmp_path, "p1", 14.0)
    edit = api._begin_edit("p1", auth.LOCAL)
    edit.stream(None, "add a page")
    _log_cost(tmp_path, "p1", 3.0)
    time.sleep(0.1)
    assert not edit.ended.is_set() and shop.cancelled == []
    shop.release.set()
    _until(edit.ended.is_set)
    assert shop.cancelled == []
    r = client.post("/v1/projects/p2/studio/turns", json={"message": "hi"})
    assert r.status_code == 429 and "daily spending limit" in r.json()["detail"]


def test_a_refused_turn_leaves_no_edit_behind(client, api, shop, monkeypatch):  # noqa: F811
    from sparrow.workshop.client import WorkshopError

    def busy(*a, **k):
        raise WorkshopError(409, "a studio turn is already running")
        yield
    monkeypatch.setattr(shop, "turn", busy)
    r = client.post("/v1/projects/p1/studio/turns", json={"message": "hi"})
    assert r.status_code == 409 and api._EDITS == {}


def test_a_broken_connection_ends_the_edit_and_tells_the_listener(client, api, shop, monkeypatch):  # noqa: F811
    def drops(*a, **k):
        yield {"kind": "status", "text": "starting"}
        raise httpx.ReadError("gone")
    monkeypatch.setattr(shop, "turn", drops)
    r = client.post("/v1/projects/p1/studio/turns", json={"message": "hi"})
    assert '"kind": "error"' in r.text and api._EDITS == {}


def test_a_runaway_edit_is_stopped_and_says_so(client, api, shop, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api._Edit, "WATCH_SECONDS", 0.05)
    monkeypatch.setenv("SPARROW_EDIT_MAX_USD", "15")
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "0")
    threading.Timer(0.2, _log_cost, (tmp_path, "p1", 15.5)).start()
    r = client.post("/v1/projects/p1/studio/turns", json={"message": "hi"})
    assert shop.cancelled == ["p1"]
    assert "cost far more than an edit should" in r.text and "stopped on request" not in r.text


def test_edits_in_progress_are_set_aside_from_the_total(client, api, shop, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "0")
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_SPEND_USD", "50")
    monkeypatch.setenv("SPARROW_MAX_PARALLEL_RUNS", "5")
    _log_cost(tmp_path, "p1", 47.0)
    _edit(api, "p1")                                      # 47 + 4 set aside
    r = client.post("/v1/projects/p2/studio/turns", json={"message": "hi"})
    assert r.status_code == 429 and "at its limit for today" in r.json()["detail"]


# ── the gateway's ceiling ─────────────────────────────────────────────────

SSE = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
USAGE = b'data: {"choices":[],"usage":{"prompt_tokens":1000,"completion_tokens":50}}\n\ndata: [DONE]\n\n'


@pytest.fixture
def gw(tmp_path, monkeypatch):
    monkeypatch.setenv("GATEWAY_SECRET", "x" * 40)
    monkeypatch.setenv("SPARROW_PROVIDER", "azure")
    monkeypatch.setenv("AZURE_APIM_KEY", "k")
    monkeypatch.setenv("AZURE_APIM_BASE_URL", "https://apim.example/openai/v1")
    monkeypatch.setenv("BACKUP_LLM", "off")
    monkeypatch.setattr(gateway, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(gateway, "USAGE_LOG", tmp_path / "usage.jsonl")
    seen, body = [], N(value=SSE + USAGE)

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=httpx.ByteStream(body.value))
    monkeypatch.setattr(gateway, "_client",
                        httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    c = TestClient(gateway.app)
    token = gateway.Tokens().issue("p1")

    def call(**extra):
        return c.post("/llm/v1/chat/completions", headers={"authorization": f"Bearer {token}"},
                      json={"model": "studio", "messages": [{"role": "user", "content": "x" * 4000}],
                            "stream": True, **extra})
    return N(call=call, seen=seen, body=body, log=tmp_path / "usage.jsonl",
             project=tmp_path / "projects" / "p1")


def _used(gw, cost):
    with gw.log.open("a") as f:
        f.write(json.dumps({"ts": time.time(), "pid": "p1", "cost": cost}) + "\n")


def _rows(gw):
    return [json.loads(line) for line in gw.log.read_text().splitlines()]


@pytest.mark.parametrize("kind", ["edit", "idle"])
def test_the_gateway_refuses_past_the_ceiling(gw, kind):
    limits.mark_work(gw.project, kind)
    assert gw.call().status_code == 200
    _used(gw, 15.0 + limits.EDIT_GRACE)
    assert gw.call().status_code == 403
    assert len(gw.seen) == 1, "nothing was sent to the provider"


def test_a_build_has_no_ceiling(gw):
    """The owner's rule: a website being built never stops because of a limit."""
    limits.mark_work(gw.project, "run")
    _used(gw, 500.0)
    assert gw.call().status_code == 200


def test_a_new_edit_starts_from_nothing(gw):
    _used(gw, 500.0)
    time.sleep(0.02)
    limits.mark_work(gw.project, "edit")
    assert gw.call().status_code == 200


def test_calls_sent_together_are_counted_before_they_answer(gw):
    limits.mark_work(gw.project, "edit")
    for _ in range(int((15 + limits.EDIT_GRACE) / gateway.CALL_GUESS)):
        gateway._admit("p1")
    assert gw.call().status_code == 403


def test_a_finished_call_is_no_longer_in_the_air(gw):
    gw.call()
    assert gateway._in_air["p1"] == {}


def test_a_run_and_its_end_are_written_for_the_gateway(client, api, tmp_path):  # noqa: F811
    release = _held(api, tmp_path, "p1")
    client.post("/v1/projects/p1/runs")
    work = tmp_path / "projects" / "p1" / limits.WORK_FILE
    assert json.loads(work.read_text())["kind"] == "run"
    release.set()
    _wait_done(api, "p1")
    _until(lambda: json.loads(work.read_text())["kind"] == "idle")


# ── every call is counted ─────────────────────────────────────────────────

@pytest.mark.parametrize("options", [{"include_usage": False}, None, "no"])
def test_a_stream_always_says_what_it_used(gw, options):
    gw.call(stream_options=options)
    assert gw.seen[0]["stream_options"]["include_usage"] is True
    (row,) = _rows(gw)
    assert row["input"] == 1000 and row["cost"] > 0 and "estimated" not in row


def test_a_call_cut_off_before_its_usage_is_estimated(gw):
    gw.body.value = SSE * 20
    gw.call()
    (row,) = _rows(gw)
    assert row["estimated"] and row["input"] == 1001 and row["output"] == 20 and row["cost"] > 0


def test_a_caller_that_hangs_up_is_still_counted(gw, monkeypatch):
    """What a stopped edit does: the reply is closed after its first piece."""
    async def go():
        async def two():
            yield SSE
            yield SSE
        r = N(status_code=200, headers={}, aclose=lambda: asyncio.sleep(0))

        async def opened(primary, backup, payload):
            return primary, r, SSE, two()
        monkeypatch.setattr(gateway, "open_with_failover", opened)
        token = gateway.Tokens().issue("p1")

        async def body():
            return json.dumps({"model": "studio", "stream": True, "messages": [
                {"role": "user", "content": "x" * 400}]}).encode()
        out = await gateway.chat_completions(
            N(headers={"authorization": f"Bearer {token}"}, body=body))
        it = out.body_iterator
        await anext(it)
        await it.aclose()
    asyncio.run(go())
    (row,) = _rows(gw)
    assert row["estimated"] and row["cost"] > 0 and gateway._in_air["p1"] == {}


def test_a_picture_is_not_estimated_by_the_length_of_its_base64():
    u = gateway.estimate_usage({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 4_000_000}},
    ]}]}, 0)
    assert u["prompt_tokens"] < 2 * gateway.PICTURE_TOKENS


def test_the_losing_copy_of_a_slow_call_is_counted():
    late, n = [], iter([0.4, 0.0])

    def call():
        wait = next(n)
        time.sleep(wait)
        return "slow" if wait else "quick"
    assert providers.hedged(call, 0.1, late.append) == "quick"
    _until(lambda: late == ["slow"])


def test_an_unused_primary_is_counted_under_its_project(monkeypatch):
    """The backup answered first; the dollars were spent on the other one."""
    providers._backup.update(until=0.0, rest=0.0)
    monkeypatch.setitem(providers.HEDGE_AFTER_BY_AGENT, "slowpoke", 0.1)

    def client_(wait, text):
        def create(**kw):
            time.sleep(wait)
            return N(usage=N(prompt_tokens=1000, completion_tokens=100, prompt_tokens_details=None),
                     choices=[N(message=N(content=text))])
        return N(chat=N(completions=N(create=create)))
    monkeypatch.setattr(providers, "backup_client", lambda: client_(0, "backup"))
    logged = []
    monkeypatch.setattr(telemetry, "emit", lambda ev, **k: logged.append(
        (ev.project or telemetry._project.get(), ev.message, ev.cost)))
    prov = object.__new__(providers.AzureAPIMProvider)
    prov.client, prov._agent_name = client_(0.4, "azure"), "slowpoke"
    try:
        with telemetry.trace("p1"):
            c = prov.complete(tier=providers.Tier.MID, system="s", user="u", max_tokens=10)
        assert c.text == "backup" and logged[0][2] == 0
        _until(lambda: len(logged) == 2)
    finally:
        providers._backup.update(until=0.0, rest=0.0)
    project, message, cost = logged[1]
    assert project == "p1" and "unused copy" in message and cost > 0


# ── briefs and suggestions ────────────────────────────────────────────────

def _shared_cost(tmp_path, user, cost):
    log = tmp_path / "projects" / "_api" / "logs" / "run.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as f:
        f.write(json.dumps({"ts": time.time(), "kind": "llm", "cost": cost,
                            "data": {"spender": user}}) + "\n")


def test_briefs_and_suggestions_count_for_the_one_who_asked(client, api, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    _shared_cost(tmp_path, "someone|else", 20.0)
    _held(api, tmp_path, "p1").set()
    assert client.post("/v1/projects/p1/runs").status_code == 202
    _wait_done(api, "p1")
    _shared_cost(tmp_path, auth.LOCAL.sub, 15.5)
    _held(api, tmp_path, "p2").set()
    assert client.post("/v1/projects/p2/runs").status_code == 429


def test_a_model_call_is_logged_with_who_it_was_for(monkeypatch):
    seen = []
    monkeypatch.setattr(telemetry, "emit", lambda ev, **k: seen.append(ev.data.get("spender")))
    args = dict(agent="a", provider="p", tier="t", model="m", system="", user="", text="",
                input_tokens=1, cached_tokens=0, output_tokens=1, cost=0.1, duration_ms=1)
    with telemetry.spending("auth0|x"):
        telemetry.log_llm(**args)
    telemetry.log_llm(**args)
    assert seen == ["auth0|x", None]


def test_suggestions_go_quiet_past_the_cap(client, api, tmp_path, monkeypatch):  # noqa: F811
    from sparrow.agents import interviewer
    asked = []
    monkeypatch.setattr(interviewer.Interviewer, "__init__", lambda self: None)
    monkeypatch.setattr(interviewer.Interviewer, "suggest",
                        lambda self, q, n: asked.append(q) or
                        {"gap": None, "hint": "", "suggestions": [{"id": "1"}]})
    monkeypatch.setenv("SPARROW_DAILY_SPEND_USD", "15")
    assert client.post("/v1/suggestions", json={"q": "a bakery"}).json()["suggestions"]
    _log_cost(tmp_path, "p1", 16.0)
    api._PAST_CAP.clear()                                 # the minute has passed
    r = client.post("/v1/suggestions", json={"q": "a bakery in"})
    assert r.status_code == 200 and r.json()["suggestions"] == [] and asked == ["a bakery"]
