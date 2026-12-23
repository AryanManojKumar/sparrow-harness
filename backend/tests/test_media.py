"""Daily limits on generated images and videos.

The money caps cannot see them. Same rule as money: new work is refused, a site
being built keeps getting its pictures.
"""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_run
from sparrow import auth, eleven, gateway, limits, media, telemetry
from sparrow.orchestrator import Event, Run, Stage
from test_asset_failures import ALL, BRIEFS, _Flaky, decided, drain
from test_limits import _held, _wait_done, api, client  # noqa: F401 — fixtures


@pytest.fixture(autouse=True)
def _small_limits(tmp_path, monkeypatch):
    for name, n in (("SPARROW_DAILY_IMAGES", 3), ("SPARROW_DAILY_VIDEOS", 1),
                    ("SPARROW_TOTAL_DAILY_IMAGES", 0), ("SPARROW_TOTAL_DAILY_VIDEOS", 0)):
        monkeypatch.setenv(name, str(n))
    monkeypatch.delenv("SPARROW_UNCAPPED_USERS", raising=False)
    monkeypatch.setattr(gateway, "PROJECTS", tmp_path / "projects")


def _site(tmp_path, pid, owner="ann", **marks):
    make_run(tmp_path, {"hero": "x"}, pid=pid)
    d = tmp_path / "projects" / pid
    auth.write_access(d, owner)
    if marks:
        (d / limits.MARKS_FILE).write_text(json.dumps(marks))
    return d.parent


def _made(pid, kind="image", n=1, age=0.0):
    for _ in range(n):
        media._append({"ts": time.time() - age, "pid": pid, "kind": kind, "n": 1})


# ── the agent's tool ─────────────────────────────────────────────────────────

def test_a_person_is_refused_past_their_limit_across_all_their_sites(tmp_path):
    _site(tmp_path, "a1")
    _site(tmp_path, "a2")
    projects = _site(tmp_path, "b1", owner="bob")
    _made("a1", n=3)
    claim, why = media.claim("a2", "image", projects)
    assert claim is None and "daily limit of 3 generated images" in why
    assert media.claim("a2", "video", projects)[0], "each kind has its own number"
    assert media.claim("b1", "image", projects)[0], "and each person"


def test_yesterdays_pictures_do_not_count(tmp_path):
    projects = _site(tmp_path, "a1")
    _made("a1", n=3, age=limits.DAY + 60)
    assert media.claim("a1", "image", projects)[0]


def test_a_burst_of_calls_cannot_slip_under_the_last_place(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    projects = _site(tmp_path, "a1")
    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda _: media.claim("a1", "image", projects)[0], range(12)))
    assert sum(c is not None for c in got) == 3


def test_a_site_being_built_gets_its_pictures_past_both_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_IMAGES", "5")
    _site(tmp_path, "old")
    projects = _site(tmp_path, "new", started_at=1.0)
    _made("old", n=9)
    assert media.claim("new", "image", projects)[0]
    _made("new", n=2)
    assert "This site already has 3" in media.claim("new", "image", projects)[1]


def test_everyone_together_is_limited_and_an_uncapped_account_too(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_UNCAPPED_USERS", "ann")
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_IMAGES", "10")
    projects = _site(tmp_path, "a1")
    _made("a1", n=9)
    assert media.claim("a1", "image", projects)[0], "no limit of their own"
    assert "Sparrow is at its daily limit" in media.claim("a1", "image", projects)[1]


def test_the_tool_tells_the_agent_to_finish_without_it(tmp_path, monkeypatch):
    _site(tmp_path, "a1")
    _made("a1", n=3)
    from sparrow.workshop import client as wclient

    def never(*a, **k):
        raise AssertionError("nothing is reserved for a refused picture")
    monkeypatch.setattr(wclient, "Workshop", never)
    text, err = gateway.generate_asset("a1", "iv", {
        "kind": "image", "prompt": "a veranda facing misty hills", "shape": "wide",
        "filename": "veranda"}, wait=True)
    assert err and "tell the owner" in text and "Do not call generate_asset" in text


# ── counting ─────────────────────────────────────────────────────────────────

def _provider(monkeypatch, status="completed", create_fails=False):
    def req(url, body=None, **_):
        if body is not None:
            if create_fails:
                raise eleven.ElevenError("HTTP 500")
            return {"id": "g1"}
        return {"status": status, "content_url": "u"}
    monkeypatch.setattr(eleven, "_req", req)
    monkeypatch.setattr(eleven, "_fetch", lambda url: b"bytes")


def test_a_picture_is_counted_once_whoever_asked(monkeypatch):
    _provider(monkeypatch)
    with telemetry.trace("p1"):
        eleven.generate("a loaf")
    assert media.used(0.0, {"p1"}) == {"image": 1, "video": 0}
    with media.holding(media.record("video", "p1")):      # claimed by the tool
        eleven.motion("steam rising")
    assert media.used(0.0, {"p1"}) == {"image": 1, "video": 1}


def test_pictures_recorded_at_the_same_moment_are_all_counted():
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda _: media.record("image", "p1"), range(300)))
    assert media.used(0.0, {"p1"})["image"] == 300


@pytest.mark.parametrize("how", [{"create_fails": True}, {"status": "failed"}])
def test_a_failed_generation_uses_nothing(monkeypatch, how):
    _provider(monkeypatch, **how)
    with telemetry.trace("p1"), pytest.raises(eleven.ElevenError):
        eleven.generate("a loaf")
    with media.holding(media.record("image", "p1")), pytest.raises(eleven.ElevenError):
        eleven.generate("a loaf")
    assert media.used(0.0)["image"] == 0


def test_a_builds_parallel_pictures_are_counted_against_its_site(tmp_path, monkeypatch):
    """They are made on other threads, which do not inherit the project's name."""
    import sparrow.agents.curator as curator_mod
    from sparrow import steps

    class Counted(_Flaky):
        def generate(self, *a, **kw):
            media.record("image")
            return super().generate(*a, **kw)
    Counted.fail = set()
    monkeypatch.setattr(curator_mod, "Curator", lambda: Counted())
    run = decided(tmp_path, BRIEFS, ALL)
    telemetry.bind(run.project_id)
    drain(steps.step_assets(run))
    assert media.used(0.0, {run.project_id})["image"] == 4


def test_the_operator_hears_when_the_total_is_near_and_reached(monkeypatch):
    from sparrow import alerts
    said = []
    monkeypatch.setattr(alerts, "notify", lambda key, title, detail="", **k: said.append(key))
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_IMAGES", "10")
    for _ in range(10):
        media.record("image", "p1")
    assert [k.split(":")[2] for k in said] == ["near", "full"]


# ── starting a site ──────────────────────────────────────────────────────────

def test_a_new_site_is_refused_up_front_but_a_started_one_goes_on(client, api, tmp_path):
    _made("p2", "video")
    r = client.post("/v1/briefs", json={"prompt": "a bakery"})
    assert r.status_code == 429 and "1 generated video" in r.json()["detail"]
    _held(api, tmp_path, "p1").set()
    assert client.post("/v1/projects/p1/runs").status_code == 429
    api._mark_site("p1", "started_at")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    _wait_done(api, "p1")


def test_pictures_a_running_build_still_needs_are_set_aside(client, api, tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_DAILY_IMAGES", "0")
    monkeypatch.setenv("SPARROW_MAX_PARALLEL_RUNS", "5")
    monkeypatch.setenv("SPARROW_TOTAL_DAILY_IMAGES", "20")
    release = _held(api, tmp_path, "p1")
    assert client.post("/v1/projects/p1/runs").status_code == 202
    _made("p2", n=5)                                   # 5 made + 15 set aside
    other = _held(api, tmp_path, "p2")
    assert client.post("/v1/projects/p2/runs").status_code == 429
    release.set()
    _wait_done(api, "p1")
    assert client.post("/v1/projects/p2/runs").status_code == 202
    other.set()
    _wait_done(api, "p2")
