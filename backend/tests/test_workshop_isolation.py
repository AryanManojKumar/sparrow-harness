"""The workshop refuses to start in production if its jails can reach the cloud.

The agent's jail shares the network by design, so the host firewall is what
keeps it off the instance metadata service and the office's private ports. A
firewall that was never applied fails silently, so production checks — from
inside a jail, as the agent would — before serving anything.

The probe itself needs bwrap (Linux); these tests replace the process runner
and check the decisions around it. `test_a_real_probe_on_linux` runs the real
thing where it can.
"""
from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from sparrow.workshop import isolation
from sparrow.workshop.config import METADATA, PLATFORM, WorkshopConfig, parse_forbidden


def _cfg(tmp_path: Path, **kw) -> WorkshopConfig:
    deps = tmp_path / "deps"
    (deps / "node_modules").mkdir(parents=True)
    node = tmp_path / "node"
    (node / "bin").mkdir(parents=True)
    return WorkshopConfig(root=tmp_path / "root", token="t" * 32, deps=deps, node=node,
                          llm_url="http://127.0.0.1:8001/llm/v1", **kw)


class _Runner:
    """Answers each probe as if `open_` were the reachable addresses, and
    records the argv so the test can see the probe ran inside bwrap."""

    def __init__(self, open_: set[tuple[str, int]]):
        self.open_, self.argvs = open_, []

    def __call__(self, argv, **kw):
        self.argvs.append(argv)
        host, port = argv[-2], int(argv[-1])
        return subprocess.CompletedProcess(argv, 0 if (host, port) in self.open_ else 3)


def test_metadata_is_always_forbidden_and_more_can_be_added():
    assert parse_forbidden("") == (METADATA, PLATFORM) == WorkshopConfig.forbidden
    assert parse_forbidden("10.0.0.2:22, 10.0.0.2:8000") == (
        METADATA, PLATFORM, ("10.0.0.2", 22), ("10.0.0.2", 8000))


@pytest.mark.parametrize("bad", ["10.0.0.2", ":22", "host:port"])
def test_a_malformed_forbidden_entry_is_refused(bad):
    with pytest.raises(RuntimeError, match="host:port"):
        parse_forbidden(bad)


def test_production_refuses_to_start_when_metadata_answers(tmp_path):
    cfg = _cfg(tmp_path, require_isolation=True)
    cfg.root.mkdir()
    with pytest.raises(RuntimeError, match="169.254.169.254:80"):
        isolation.enforce(cfg, run=_Runner({METADATA}))


def test_production_starts_when_everything_forbidden_is_blocked(tmp_path):
    cfg = _cfg(tmp_path, require_isolation=True, forbidden=parse_forbidden("10.0.0.2:8000"))
    cfg.root.mkdir()
    runner = _Runner(set())
    findings = isolation.enforce(cfg, run=runner)
    assert [f.reachable for f in findings] == [False] * 3
    assert all(a[0] == "bwrap" for a in runner.argvs), "probed from inside a jail"


def test_a_laptop_without_the_requirement_is_told_but_not_stopped(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.root.mkdir()
    findings = isolation.enforce(cfg, run=_Runner({METADATA}))
    assert findings[0].reachable


def test_the_workshop_app_checks_before_it_serves(tmp_path, monkeypatch):
    from sparrow.workshop import app as app_mod
    cfg = _cfg(tmp_path, require_isolation=True)
    calls = []
    monkeypatch.setattr(isolation, "enforce",
                        lambda c, run=None: calls.append(c) or (_ for _ in ()).throw(
                            RuntimeError("refusing to start")))
    with pytest.raises(RuntimeError, match="refusing to start"):
        app_mod.create_app(cfg, studio=object())
    assert calls == [cfg]


@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("bwrap")
                    or not shutil.which("node"), reason="needs Linux, bwrap and node")
def test_a_real_probe_on_linux(tmp_path):
    """From inside a real jail: a port that listens is reachable. One of this
    machine's own that is only closed for now is not blocked either: on one
    server the office may start after the workshop. Elsewhere, refused is blocked."""
    node_prefix = Path(shutil.which("node")).resolve().parent.parent
    deps = tmp_path / "deps"
    (deps / "node_modules").mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    cfg = WorkshopConfig(root=root, token="t" * 32, deps=deps, node=node_prefix,
                         llm_url="http://127.0.0.1:8001/llm/v1")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    threading.Thread(target=lambda: srv.accept(), daemon=True).start()
    try:
        assert isolation.probe(cfg, "127.0.0.1", port) is True
    finally:
        srv.close()
    assert isolation.probe(cfg, "127.0.0.1", port) is True
    assert isolation.probe(cfg, "127.0.0.2", port) is False
