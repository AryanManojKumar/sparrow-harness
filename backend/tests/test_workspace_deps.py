"""A new project's office-side workspace gets no node_modules under the agent builder.

The agent builds in the workshop against one shared, read-only node_modules,
and the source is shipped there without one. The office used to run
`pnpm install` for every project anyway: ~560 MB each that nothing read, a
Node toolchain the office's machine had to carry, and — on Windows, where a
bare "pnpm" cannot be launched — a project creation that failed outright.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from sparrow import steps
from sparrow.orchestrator import Run


def _scaffold(tmp_path: Path) -> Path:
    s = tmp_path / "scaffold"
    (s / "node_modules" / "next").mkdir(parents=True)
    (s / "src").mkdir()
    (s / "next.config.ts").write_text("const c = {\n  trailingSlash: true,\n};\n")
    (s / "package.json").write_text("{}")
    return s


def test_the_agent_builder_installs_nothing_in_the_office(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_BUILDER", "agent")
    calls = []
    monkeypatch.setattr(steps, "install_deps", lambda ws: calls.append(ws))
    run = Run("p1", tmp_path, {})
    steps.make_workspace(run, _scaffold(tmp_path))
    assert calls == []
    assert not (run.workspace / "node_modules").exists(), "the scaffold's must not be copied"
    assert 'basePath: "/projects/p1/preview"' in (run.workspace / "next.config.ts").read_text()


def test_the_section_builder_still_installs_where_it_builds(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_BUILDER", "sections")
    calls = []
    monkeypatch.setattr(steps, "install_deps", lambda ws: calls.append(ws))
    run = Run("p1", tmp_path, {})
    steps.make_workspace(run, _scaffold(tmp_path))
    assert calls == [run.workspace]


def test_without_pnpm_the_reason_is_said_rather_than_a_bare_file_not_found(tmp_path,
                                                                           monkeypatch):
    monkeypatch.setattr(steps.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="pnpm is not installed"):
        steps.install_deps(tmp_path)
