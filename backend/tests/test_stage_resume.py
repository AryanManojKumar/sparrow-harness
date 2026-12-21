"""A restart must resume, not re-run.

`Run.stage` lived only in memory. Restarting the server sent every project back
to `brief`, and the next /advance re-extracted every reference site — a whole
run's cost, spent silently, on work already done. It happened on a live project:
a rebuild set the stage to `assets`, the server restarted, and the next advance
began at `brief` and went straight into `sources`.

The orchestrator's own docstring claimed a run resumes from where it halted.
Sections and decisions persisted; the pointer to the current stage did not.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from conftest import make_run
from sparrow.blackboard.schema import Blackboard
from sparrow.blackboard.store import Store
from sparrow.orchestrator import Stage


@pytest.fixture
def paths(tmp_path, monkeypatch):
    import sparrow.api as api
    api._RUNS.clear()
    make_run(tmp_path, {"hero": "x"}, pid="p1")
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    return api, tmp_path / "projects/p1/blackboard.json"


def test_a_saved_stage_is_restored_on_a_cold_load(paths):
    api, bb_path = paths
    Store(bb_path).set_stage("build")
    api._RUNS.clear()                      # the restart
    assert api._run_for("p1").stage is Stage.BUILD


def test_a_project_that_never_ran_starts_at_the_beginning(paths, tmp_path):
    """A genuinely empty project — `make_run` is not one.

    This used to assert on the make_run fixture, which writes sections AND a
    design system. It passed only because nothing looked at those; once the
    stage could be inferred from them the fixture correctly resolved to `build`,
    and the test's name turned out to describe something it never built.
    """
    import json
    api, _ = paths
    d = tmp_path / "projects/never-ran"
    d.mkdir(parents=True)
    (d / "blackboard.json").write_text(
        json.dumps({"project_id": "never-ran", "version": 0}))
    api._RUNS.clear()
    assert api._run_for("never-ran").stage is Stage.BRIEF


def test_the_make_run_fixture_resolves_to_build(paths):
    """What that test was actually asserting on: a project with sections and a
    design system but no export is mid-build, not at the beginning."""
    api, _ = paths
    assert api._run_for("p1").stage is Stage.BUILD


def test_an_unknown_stage_string_does_not_crash_the_load(paths):
    api, bb_path = paths
    Store(bb_path).set_stage("teleport")   # e.g. a stage renamed since
    api._RUNS.clear()
    # Falling back beats refusing to open the project at all.
    assert api._run_for("p1").stage is Stage.BRIEF


def test_set_stage_does_not_append_a_decision(paths):
    _api, bb_path = paths
    store = Store(bb_path)
    before = len(store.load().decisions)
    store.set_stage("design")
    store.set_stage("build")
    # Eleven rows of "now at build" would bury the decisions a human wants.
    assert len(store.load().decisions) == before


def test_setting_the_same_stage_twice_does_not_rewrite_the_file(paths):
    _api, bb_path = paths
    store = Store(bb_path)
    store.set_stage("build")
    v = store.load().version
    store.set_stage("build")
    assert store.load().version == v


def test_the_pointer_survives_a_real_round_trip(paths):
    _api, bb_path = paths
    Store(bb_path).set_stage("verify")
    assert Blackboard.model_validate_json(bb_path.read_text()).stage == "verify"


# ── stop ────────────────────────────────────────────────────────────────────

def test_a_stage_that_fails_because_it_was_stopped_reports_stopped(tmp_path):
    """/stop cancels the agent's turn, and the build step raises on the turn's
    error. That is the stop the owner asked for — resumable, not "failed"."""
    from sparrow.orchestrator import Event, Run

    def build(run):
        yield Event(Stage.BUILD, "progress", "building")
        run.stop_requested = True       # /stop arrived; the cancelled turn raises
        raise RuntimeError("the agent's turn ended with an error")

    run = Run("p1", tmp_path, {Stage.BUILD: build})
    run.stage = Stage.BUILD
    kinds = [e.kind for e in run.advance()]
    assert kinds[-1] == "stopped" and "failed" not in kinds
    assert run.stage is Stage.BUILD, "the next advance resumes the same stage"


def test_stop_cancels_a_studio_turn_with_no_run_streaming(paths, monkeypatch):
    api, _ = paths
    cancelled: list[str] = []

    class Shop:
        def cancel(self, pid):
            cancelled.append(pid)
            return True

    monkeypatch.setattr(api, "Workshop", Shop)
    r = TestClient(api.app).delete("/v1/projects/p1/runs/current")
    assert r.status_code == 202 and r.json()["agent_stopped"] is True
    assert cancelled == ["p1"]


def test_stop_with_nothing_running_says_so(paths, monkeypatch):
    api, _ = paths

    class Shop:
        def cancel(self, pid):
            return False

    monkeypatch.setattr(api, "Workshop", Shop)
    assert TestClient(api.app).delete("/v1/projects/p1/runs/current").status_code == 409


def test_the_preview_gate_raised_by_verify_survives_a_restart(paths):
    """VERIFY raises the preview gate while the pointer still says verify; the
    restore deleted it as belonging to another stage."""
    import json

    api, bb_path = paths
    Store(bb_path).set_stage("verify")
    (bb_path.parent / "pending.json").write_text(json.dumps({
        "gate": "gate:preview", "question": "Ship it?",
        "options": [{"choice": "approve"}], "artifacts": []}))
    api._RUNS.clear()                      # the restart
    run = api._run_for("p1")
    run.restore_pending()
    assert run.pending is not None and run.pending.gate is Stage.GATE_PREVIEW
    assert (bb_path.parent / "pending.json").is_file()
