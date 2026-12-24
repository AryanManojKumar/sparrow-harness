"""With sign-in on, the office never runs a site's own code.

`pnpm build` executes what the model wrote, and the office process has the
provider keys in its environment. Sites are built in the workshop's jail; the
old section builder, which builds here, is for one person on their own machine.
"""
from __future__ import annotations

import subprocess

import pytest
from fastapi.testclient import TestClient

from conftest import make_run
from sparrow import agent_build, auth, preflight


@pytest.fixture
def ran(monkeypatch):
    calls: list = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.delenv("SPARROW_AUTH", raising=False)


@pytest.mark.parametrize("setting", ["sections", "Sections", "agnet"])
def test_the_office_does_not_start_with_the_old_builder(signed_in, monkeypatch, setting):
    import sparrow.api as api
    monkeypatch.setenv("SPARROW_BUILDER", setting)
    with pytest.raises(agent_build.OfficeBuildRefused):
        with TestClient(api.app):
            pass


def test_the_default_builder_starts(signed_in, monkeypatch):
    monkeypatch.delenv("SPARROW_BUILDER", raising=False)
    agent_build.check_builder()
    monkeypatch.setenv("SPARROW_BUILDER", "agent")
    agent_build.check_builder()


def test_the_build_step_itself_refuses(signed_in, ran, tmp_path):
    from sparrow.cli import _run_build
    with pytest.raises(agent_build.OfficeBuildRefused):
        _run_build(tmp_path)
    assert ran == []


def test_repairing_a_preview_does_not_build_here_either(ran, tmp_path, monkeypatch):
    import sparrow.api as api
    api._RUNS.clear()
    run = make_run(tmp_path, {"hero": "x"}, pid="p1")
    config = run.workspace / "next.config.ts"
    before = config.read_text() if config.is_file() else None
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    # Signed in as the owner, without a real token: only the build rule is on trial.
    monkeypatch.setattr(agent_build.auth, "auth_disabled", lambda: False)
    monkeypatch.setitem(api.app.dependency_overrides, api._guard, lambda: auth.LOCAL)
    r = TestClient(api.app).put("/v1/projects/p1/preview")
    assert r.status_code == 409 and "sign-in is on" in r.json()["detail"]
    assert ran == []
    assert (config.read_text() if config.is_file() else None) == before


def test_one_person_on_their_own_machine_may_still_use_it(ran, tmp_path, monkeypatch):
    from sparrow.cli import _run_build
    monkeypatch.setenv("SPARROW_AUTH", "off")
    monkeypatch.setenv("SPARROW_BUILDER", "sections")
    agent_build.check_builder()
    assert _run_build(tmp_path) == (True, "")
    assert ran == [["pnpm", "build"]]


def test_the_server_check_names_the_setting():
    found = [m.what for m in preflight.office({"SPARROW_BUILDER": "sections"}, {})]
    assert "SPARROW_BUILDER" in found
    assert "SPARROW_BUILDER" not in [m.what for m in preflight.office({}, {})]
