"""Alerts: a person hears about what broke, once, with nothing secret in it.

What they hold:

- one message per kind of problem per quiet window; repeats are counted and
  reported with the next one
- a model call failing is an alert at once, its repeats are folded
- every secret value in the environment is blanked before a message leaves
- the events that alert are the ones telemetry already writes: exceptions,
  failed model calls, 5xx, failed run stages, browser crashes, studio errors
- a broken alerter never breaks logging
- the watchdog alerts on a second failure in a row, reminds hourly, and says
  when a check recovers
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sparrow import alerts, auth, telemetry, watchdog


@pytest.fixture
def sent(monkeypatch):
    out: list[str] = []
    monkeypatch.setattr(alerts, "deliver", lambda content, wait=False: out.append(content))
    return out


# ------------------------------------------------------------------ alerts

def test_one_kind_of_problem_is_one_message_per_window(sent):
    assert alerts.notify("k", "Broke", now=1000)
    assert not alerts.notify("k", "Broke", now=1010)
    assert not alerts.notify("k", "Broke", now=1020)
    assert len(sent) == 1
    assert alerts.notify("k", "Broke", now=1000 + alerts.QUIET_S + 1)
    assert "+2 more since the last alert" in sent[1]


def test_different_problems_are_not_grouped(sent):
    alerts.notify("a", "A", now=1000)
    alerts.notify("b", "B", now=1000)
    assert len(sent) == 2


def test_a_threshold_waits_for_the_count(sent):
    assert not alerts.notify("p", "Down", at=3, within=600, now=0)
    assert not alerts.notify("p", "Down", at=3, within=600, now=100)
    assert alerts.notify("p", "Down", at=3, within=600, now=200)


def test_a_threshold_forgets_old_failures(sent):
    alerts.notify("p", "Down", at=3, within=600, now=0)
    alerts.notify("p", "Down", at=3, within=600, now=100)
    assert not alerts.notify("p", "Down", at=3, within=600, now=900)
    assert sent == []


def test_secrets_are_blanked_before_sending(sent, monkeypatch):
    monkeypatch.setenv("DEMO_API_KEY", "sk-very-secret-value")
    monkeypatch.setenv("DEMO_REGION", "ap-mumbai-1-not-secret")
    alerts.notify("k", "Auth failed with sk-very-secret-value",
                  "header: Bearer sk-very-secret-value; region ap-mumbai-1-not-secret")
    assert "sk-very-secret-value" not in sent[0]
    assert "[DEMO_API_KEY]" in sent[0]
    assert "ap-mumbai-1-not-secret" in sent[0]


def test_a_huge_detail_still_fits_in_discord(sent):
    alerts.notify("k", "Big", "x" * 10_000)
    assert len(sent[0]) <= alerts.DISCORD_LIMIT
    assert sent[0].endswith("```")


def test_no_webhook_means_nothing_is_posted(monkeypatch):
    posted = []
    monkeypatch.setattr(alerts, "_post", lambda url, content: posted.append(content))
    alerts.deliver("hello", wait=True)
    assert posted == []
    monkeypatch.setenv("SPARROW_ALERT_WEBHOOK", "https://discord.test/hook")
    alerts.deliver("hello", wait=True)
    assert posted == ["hello"]


def test_an_unreachable_webhook_raises_nothing():
    alerts._post("http://127.0.0.1:9/never", "hi")   # port 9: nothing listens


# --------------------------------------------------------------- telemetry

def test_an_exception_alerts_with_its_traceback(sent):
    try:
        {}["missing"]
    except KeyError as e:
        ev = telemetry.log_error("GET /v1/x", e)
    assert "test_alerts.py" in ev.data["traceback"]
    assert len(sent) == 1 and "KeyError" in sent[0] and "test_alerts.py" in sent[0]


def test_the_same_error_with_different_numbers_is_one_alert(sent):
    for n in (1, 2, 3):
        telemetry.log_error("run", ValueError(f"bad row {n}"))
    assert len(sent) == 1


def _llm_failure():
    telemetry.log_llm(agent="build", provider="azure", tier="pro", model="m1", system="",
                      user="", text="", input_tokens=0, cached_tokens=0, output_tokens=0,
                      cost=0, duration_ms=1, error="503 upstream")


def test_the_first_failed_model_call_is_told_and_repeats_are_folded(sent):
    _llm_failure()
    assert len(sent) == 1 and "m1" in sent[0] and "503 upstream" in sent[0]
    _llm_failure()
    _llm_failure()
    assert len(sent) == 1


def test_a_5xx_alerts_and_a_4xx_does_not(sent):
    telemetry.log_http("GET", "/v1/projects/abc/plan", 404, 3)
    assert sent == []
    telemetry.log_http("GET", "/v1/projects/abc/plan", 500, 3)
    telemetry.log_http("GET", "/v1/projects/xyz/plan", 502, 3)
    assert len(sent) == 1, "the same route on another project is the same problem"


def test_a_failed_stage_alerts_and_a_finished_one_does_not(sent):
    telemetry.log_stage("build", "done", "built 10 sections")
    assert sent == []
    telemetry.log_stage("build", "failed", "model refused")
    assert len(sent) == 1 and "Run failed at build" in sent[0]


def test_a_broken_alerter_never_breaks_logging(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise RuntimeError("discord down")
    monkeypatch.setattr(alerts, "notify", boom)
    telemetry.log_error("x", ValueError("y"))
    assert "ValueError" in (tmp_path / "logs" / "sparrow.jsonl").read_text(encoding="utf-8")


# --------------------------------------------------------------------- api

@pytest.fixture
def client():
    import sparrow.api as api
    return TestClient(api.app)


def test_a_browser_crash_is_logged_and_alerted(client, sent, tmp_path):
    r = client.post("/v1/client-errors", json={"message": "Maximum update depth exceeded",
                                               "stack": "at PromptConsole", "url": "/build"})
    assert r.status_code == 204
    assert "client_error" in (tmp_path / "logs" / "sparrow.jsonl").read_text(encoding="utf-8")
    assert any("Browser error: Maximum update depth" in m for m in sent)


def test_an_oversized_browser_report_is_refused(client, sent):
    r = client.post("/v1/client-errors", json={"message": "x" * 5000})
    assert r.status_code == 422
    assert not any("Browser error" in m for m in sent)


def test_total_spend_warns_at_half_nine_tenths_and_full_once_a_day(sent):
    import sparrow.api as api
    api._spend_alert(20.0, 10.0, 50.0)
    assert sent == [], "money set aside is not money spent"
    api._spend_alert(26.0, 0.0, 50.0)
    api._spend_alert(30.0, 0.0, 50.0)
    assert len(sent) == 1 and "50%" in sent[0]
    api._spend_alert(46.0, 0.0, 50.0)
    assert len(sent) == 2 and "90%" in sent[1]
    api._spend_alert(46.0, 10.0, 50.0)
    api._spend_alert(52.0, 0.0, 50.0)
    assert len(sent) == 3 and "being refused" in sent[2]


def test_a_build_costing_far_too_much_alerts_once_and_goes_on(sent, monkeypatch):
    from types import SimpleNamespace

    import sparrow.api as api
    from sparrow.orchestrator import Stage
    cost = {"total": 5.0}
    monkeypatch.setattr(api, "_real_spend", lambda pid: cost)
    run = SimpleNamespace(stage=Stage.BUILD, stop_requested=False)
    live = api._Live("p1", run)
    cost["total"] = 34.0                    # 29 in this run
    live._check_cost()
    assert sent == []
    cost["total"] = 36.0
    live._check_cost()
    live._check_cost()
    assert len(sent) == 1 and "passed $30" in sent[0] and not run.stop_requested


def test_a_studio_error_alerts_and_a_stop_does_not(sent):
    import sparrow.api as api
    api._studio_failed("p1", {"kind": "error", "text": "stopped", "stopped": True})
    api._studio_failed("p1", {"kind": "reply", "text": "done"})
    assert sent == []
    api._studio_failed("p1", {"kind": "error", "text": "runtime exited 137"})
    assert len(sent) == 1 and "runtime exited" in sent[0]


# ---------------------------------------------------------------- watchdog

def test_the_watchdog_waits_for_a_second_failure():
    state: dict = {}
    assert watchdog.step(state, {"office": "refused"}, 0) == []
    out = watchdog.step(state, {"office": "refused"}, 60)
    assert len(out) == 1 and "Down: office" in out[0] and "refused" in out[0]


def test_the_watchdog_reminds_hourly_not_every_minute():
    state: dict = {}
    for t in range(0, 3000, 60):
        watchdog.step(state, {"office": "refused"}, t)
    assert watchdog.step(state, {"office": "refused"}, 3000) == []
    out = watchdog.step(state, {"office": "refused"}, 60 + watchdog.REMIND_S)
    assert len(out) == 1 and "Down (still): office" in out[0]


def test_the_watchdog_says_when_it_recovers():
    state: dict = {}
    watchdog.step(state, {"office": "refused"}, 0)
    watchdog.step(state, {"office": "refused"}, 60)
    out = watchdog.step(state, {"office": None}, 600)
    assert len(out) == 1 and "Recovered: office" in out[0] and "10 min" in out[0]


def test_a_blip_that_never_alerted_recovers_silently():
    state: dict = {}
    watchdog.step(state, {"office": "refused"}, 0)
    assert watchdog.step(state, {"office": None}, 60) == []


def test_the_watchdog_checks_everything_it_promises():
    assert set(watchdog.checks()) == {"office", "gateway", "workshop", "disk"}
    assert watchdog.checks()["disk"]() is None or "used" in watchdog.checks()["disk"]()


def test_with_a_container_per_project_no_shared_workshop_is_missed(monkeypatch):
    from sparrow import watchdog
    monkeypatch.delenv("SPARROW_ROOMS", raising=False)
    assert "workshop" in watchdog.checks()
    monkeypatch.setenv("SPARROW_ROOMS", "azure")
    assert set(watchdog.checks()) == {"office", "gateway", "disk"}
