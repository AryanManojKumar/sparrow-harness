"""The /v1 HTTP contract: resources, status codes, one error shape.

The API moved from verbs (`/advance`, `/stop`, `/studio/undo`) to resources
under /v1. What these tests hold is the part a client depends on and a refactor
could quietly break: a run is a resource with its own URL, a run that finished
before anyone subscribed still replays in full, every error is an RFC 9457
problem with a string `detail`, and paging never skips or repeats a row.
"""
from __future__ import annotations

import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_run
from sparrow.orchestrator import Event, Run, Stage


@pytest.fixture
def api(tmp_path, monkeypatch):
    import sparrow.api as api
    for d in (api._RUNS, api._LIVE, api._LATEST):
        d.clear()
    api._ADVANCING.clear()
    make_run(tmp_path, {"hero": "x"}, pid="p1")
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    yield api
    for d in (api._RUNS, api._LIVE, api._LATEST):
        d.clear()
    api._ADVANCING.clear()


@pytest.fixture
def client(api):
    return TestClient(api.app)


def _held_run(api, tmp_path):
    """A run whose BUILD stage waits for `release`, so a test can look at it
    while it is genuinely in flight."""
    release = threading.Event()

    def build(run):
        release.wait(10)
        yield Event(Stage.BUILD, "progress", "built the hero")

    run = Run("p1", tmp_path, {Stage.BUILD: build})
    run.stage = Stage.BUILD
    api._RUNS["p1"] = run
    return run, release


def _wait_done(api, rid, timeout=10.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        live = api._LATEST.get("p1")
        if live is not None and live.id == rid and live.done:
            return
        time.sleep(0.02)
    raise AssertionError("the run never finished")


# ── errors ────────────────────────────────────────────────────────────────

def test_an_unknown_project_is_a_problem_document(client):
    r = client.get("/v1/projects/nope")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["type"] == "about:blank" and body["title"] == "Not Found"
    assert body["status"] == 404 and isinstance(body["detail"], str)


def test_a_route_that_does_not_exist_answers_in_the_same_shape(client):
    r = client.get("/v1/nothing-here")
    assert r.status_code == 404 and r.json()["title"] == "Not Found"


def test_a_schema_error_has_a_string_detail_and_the_raw_errors_beside_it(client):
    r = client.post("/v1/briefs", json={})
    assert r.status_code == 422
    body = r.json()
    assert isinstance(body["detail"], str) and "prompt" in body["detail"]
    assert body["errors"] and body["errors"][0]["loc"][-1] == "prompt"


@pytest.mark.parametrize("method,path", [
    ("post", "/projects/p1/advance"), ("post", "/projects/p1/stop"),
    ("get", "/projects/p1/events"), ("post", "/interview"), ("post", "/suggest"),
    ("get", "/projects"), ("post", "/projects/p1/studio/undo"),
])
def test_the_old_verb_routes_are_gone(client, method, path):
    assert getattr(client, method)(path).status_code in (404, 405)


def test_the_preview_did_not_move(client):
    """Its path is compiled into every export as basePath."""
    paths = client.app.openapi()["paths"]
    assert "/projects/{pid}/preview/{path}" in paths
    assert not any(p.startswith("/v1/") and p.endswith("/preview/{path}") for p in paths)


# ── creating ──────────────────────────────────────────────────────────────

def test_creating_a_project_answers_201_with_its_location(client, api, monkeypatch):
    monkeypatch.setattr(api.steps, "make_workspace", lambda run, scaffold: None)
    r = client.post("/v1/projects", json={
        "project_id": "fresh", "category": "B2B SaaS", "offering": "x",
        "audience": "y", "tone": "z", "primary_action": "Start"})
    assert r.status_code == 201, r.text
    assert r.headers["location"] == "/v1/projects/fresh"
    assert client.get(r.headers["location"]).status_code == 200


def test_creating_one_that_exists_is_a_conflict(client):
    r = client.post("/v1/projects", json={
        "project_id": "p1", "category": "a", "offering": "b", "audience": "c",
        "tone": "d", "primary_action": "e"})
    assert r.status_code == 409 and r.json()["status"] == 409


# ── runs ──────────────────────────────────────────────────────────────────

def test_starting_a_run_answers_202_with_the_runs_url(client, api, tmp_path):
    _, release = _held_run(api, tmp_path)
    r = client.post("/v1/projects/p1/runs")
    assert r.status_code == 202, r.text
    run = r.json()
    assert run["status"] == "running" and run["id"].startswith("run_")
    assert r.headers["location"] == f"/v1/projects/p1/runs/{run['id']}"
    assert run["links"]["events"] == r.headers["location"] + "/events"
    release.set()
    _wait_done(api, run["id"])


def test_a_second_start_attaches_to_the_run_in_flight(client, api, tmp_path):
    _, release = _held_run(api, tmp_path)
    first = client.post("/v1/projects/p1/runs").json()
    again = client.post("/v1/projects/p1/runs")
    assert again.status_code == 200, "attached, not started"
    assert again.json()["id"] == first["id"]
    assert client.get("/v1/projects/p1/runs/current").json()["id"] == first["id"]
    release.set()
    _wait_done(api, first["id"])


def test_a_run_that_finished_before_anyone_listened_still_replays(client, api, tmp_path):
    """The race the run id exists for: a leg can reach its gate in
    milliseconds, before the client's GET for events arrives."""
    _, release = _held_run(api, tmp_path)
    rid = client.post("/v1/projects/p1/runs").json()["id"]
    release.set()
    _wait_done(api, rid)

    assert client.get(f"/v1/projects/p1/runs/{rid}").json()["status"] == "finished"
    body = client.get(f"/v1/projects/p1/runs/{rid}/events").text
    assert "built the hero" in body and body.rstrip().endswith("data: {}")
    assert "event: end" in body


def test_current_with_nothing_running(client, api):
    assert client.get("/v1/projects/p1/runs/current").status_code == 404
    body = client.get("/v1/projects/p1/runs/current/events").text
    assert body.startswith("event: end")


def test_an_unknown_run_id_is_a_404(client, api):
    assert client.get("/v1/projects/p1/runs/run_nope").status_code == 404
    assert client.get("/v1/projects/p1/runs/run_nope/events").status_code == 404


def test_deleting_the_run_stops_it_at_its_next_event(client, api, tmp_path, monkeypatch):
    class Shop:
        def cancel(self, pid):
            return False

    monkeypatch.setattr(api, "Workshop", Shop)
    _, release = _held_run(api, tmp_path)
    rid = client.post("/v1/projects/p1/runs").json()["id"]

    r = client.delete(f"/v1/projects/p1/runs/{rid}")
    assert r.status_code == 202 and r.json()["run_id"] == rid
    release.set()
    _wait_done(api, rid)
    kinds = [e["kind"] for e in api._LATEST["p1"].history]
    assert kinds[-1] == "stopped"
    assert client.delete(f"/v1/projects/p1/runs/{rid}").status_code == 409


# ── paging ────────────────────────────────────────────────────────────────

def test_pages_cover_every_project_once_newest_first(client, api, tmp_path):
    for i, pid in enumerate(["a", "b", "c"]):
        make_run(tmp_path, {"hero": "x"}, pid=pid)
        bb = tmp_path / "projects" / pid / "blackboard.json"
        os.utime(bb, (2_000_000_000 + i, 2_000_000_000 + i))   # c newest

    first = client.get("/v1/projects", params={"limit": 2}).json()
    assert [r["project_id"] for r in first["items"]] == ["c", "b"]
    assert first["next_cursor"]
    rest = client.get("/v1/projects", params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert [r["project_id"] for r in rest["items"]] == ["a", "p1"]
    assert rest["next_cursor"] is None


def test_a_cursor_the_api_did_not_issue_is_a_400(client):
    r = client.get("/v1/projects", params={"cursor": "not-a-cursor"})
    assert r.status_code == 400 and "next_cursor" in r.json()["detail"]


def test_a_limit_out_of_range_is_refused(client):
    assert client.get("/v1/projects", params={"limit": 0}).status_code == 422
    assert client.get("/v1/projects", params={"limit": 201}).status_code == 422


# ── studio ────────────────────────────────────────────────────────────────

def test_previous_is_undo_and_an_id_is_a_restore(client, api, monkeypatch):
    calls: list[tuple] = []

    class Shop:
        def undo(self, pid):
            calls.append(("undo", pid))
            return {"checkpoint": "new-1"}

        def restore(self, pid, cid):
            calls.append(("restore", pid, cid))
            return {"checkpoint": "new-2"}

    monkeypatch.setattr(api, "Workshop", Shop)
    r = client.post("/v1/projects/p1/studio/restores", json={"checkpoint_id": "previous"})
    assert r.status_code == 201
    client.post("/v1/projects/p1/studio/restores", json={"checkpoint_id": "abc123"})
    assert calls == [("undo", "p1"), ("restore", "p1", "abc123")]


# ── a gate saved before /v1 ───────────────────────────────────────────────

def test_a_gate_saved_before_v1_is_served_with_v1_urls(api):
    old = [{"specimen": "/projects/p1/specimens/direction-0.png"},
           {"choices": [{"choice": "upload", "post_file_to": "/projects/p1/assets/hero-1"}]},
           {"preview": "/projects/p1/preview/index.html"},
           {"elsewhere": "/projects/other/specimens/x.png"}]
    assert api._legacy_urls("p1", old) == [
        {"specimen": "/v1/projects/p1/specimens/direction-0.png"},
        {"choices": [{"choice": "upload", "put_file_to": "/v1/projects/p1/assets/hero-1"}]},
        {"preview": "/projects/p1/preview/index.html"},
        {"elsewhere": "/projects/other/specimens/x.png"}]
