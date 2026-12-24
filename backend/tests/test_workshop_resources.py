"""One project cannot take the whole machine.

The jail's limits are tried for real, on Linux with a systemd for this user:
code that takes too much is stopped, and nothing outside its jail notices.
Everything read whole into memory has a largest size.
"""
from __future__ import annotations

import io
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from sparrow.workshop import files, resources, store
from sparrow.workshop.jail import JailMounts, launcher_script

# A project's limits are set once, so each test below has a project of its own.
real = pytest.mark.skipif(not resources.available(), reason="needs Linux with a user systemd")


def _project(tmp_path, pid="p1"):
    p = store.project(tmp_path, pid)
    p.workspace.mkdir(parents=True)
    p.home.mkdir()
    return p


def _until(ok, timeout=10.0):
    t0 = time.monotonic()
    while not ok():
        assert time.monotonic() - t0 < timeout, "never happened"
        time.sleep(0.05)


# ── memory and processes ──────────────────────────────────────────────────

@real
def test_code_that_takes_too_much_memory_is_killed(monkeypatch):
    monkeypatch.setattr(resources, "MEMORY_MB", 200)
    hog = [sys.executable, "-c", "x = bytearray(600_000_000)\nprint('got it all')"]
    r = subprocess.run(resources.limited(hog, "hog"), capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "got it all" not in r.stdout
    assert "got it all" in subprocess.run(hog, capture_output=True, text=True).stdout


@real
def test_the_agent_outlives_a_build_that_was_killed(monkeypatch):
    monkeypatch.setattr(resources, "MEMORY_MB", 200)
    script = f"{sys.executable} -c 'x = bytearray(600_000_000)'; echo still here"
    r = subprocess.run(resources.limited(["sh", "-c", script], "outlives"), capture_output=True,
                       text=True, timeout=30)
    assert "still here" in r.stdout


@real
def test_processes_are_limited(monkeypatch):
    monkeypatch.setattr(resources, "TASKS", 30)
    script = "import subprocess\nn = 0\ntry:\n" \
             "  for _ in range(100): subprocess.Popen(['sleep', '5']); n += 1\n" \
             "except OSError: pass\nprint(n)"
    r = subprocess.run(resources.limited([sys.executable, "-c", script], "forks"),
                       capture_output=True, text=True, timeout=30)
    resources.stop("forks")
    assert 0 < int(r.stdout) < 30


@real
def test_code_in_the_jail_cannot_lift_its_limit(monkeypatch):
    """It can make namespaces, so it can mount the cgroup files and rewrite the
    limits of its own cgroup. The limit that counts is one level above."""
    monkeypatch.setattr(resources, "MEMORY_MB", 200)
    script = ("mkdir /tmp/c && mount -t cgroup2 none /tmp/c && echo mounted; "
              "echo max > /tmp/c/memory.max; "
              f"{sys.executable} -c \"x = bytearray(600_000_000); print('got it all')\"")
    jail = ["bwrap", "--unshare-all", "--ro-bind", "/", "/", "--tmpfs", "/tmp", "--proc", "/proc",
            "--cap-add", "ALL", "sh", "-c", script]
    r = subprocess.run(resources.limited(jail, "escape"), capture_output=True, text=True, timeout=30)
    assert "mounted" in r.stdout, "the attempt itself must work: " + r.stderr
    assert "got it all" not in r.stdout


@real
def test_a_projects_jails_share_one_limit(monkeypatch):
    monkeypatch.setattr(resources, "MEMORY_MB", 300)
    hog = [sys.executable, "-c",
           "import time\nx = bytearray(200_000_000)\nprint('held', flush=True)\ntime.sleep(2)"]
    two = [subprocess.Popen(resources.limited(hog, pid), stdout=subprocess.PIPE, text=True)
           for pid in ("one", "one")]
    assert sorted(p.wait(20) != 0 for p in two) == [False, True]
    for p in two:
        p.stdout.close()
    two = [subprocess.Popen(resources.limited(hog, pid)) for pid in ("one", "two")]
    assert [p.wait(20) for p in two] == [0, 0], "another project has its own"


@real
def test_stopping_one_project_leaves_a_similar_name_alone():
    def sleeper(pid):
        return subprocess.Popen(resources.limited(["sleep", "30"], pid))
    a, b = sleeper("site"), sleeper("site-2")
    try:
        _until(lambda: {"site", "site-2"} <= resources.running())
        resources.stop("site")
        a.wait(5)
        assert b.poll() is None and "site" not in resources.running() - {"site-2"}
    finally:
        resources.stop("site-2")
        b.wait(5)


@real
def test_the_agents_launcher_is_limited_and_can_run_twice(tmp_path):
    p = _project(tmp_path)
    m = JailMounts(workspace=p.workspace, home=p.home, node=Path("/usr/share"),
                   node_modules=Path("/usr/share"))
    (p.workspace / "node_modules").mkdir()
    tool = tmp_path / "tool.sh"
    script = launcher_script(m, Path("/usr/bin/cat"), (), resources.limited_shell("p1"))
    tool.write_text(script)
    env = {"PATH": "/usr/bin:/bin", "DSH_HOME": str(p.home)}     # nothing else passed on
    for _ in range(2):
        r = subprocess.run(["sh", str(tool), "/proc/self/oom_score_adj"], env=env,
                           capture_output=True, text=True, timeout=30)
        assert r.stdout.strip() == "700", r.stderr


def test_without_a_user_systemd_a_server_refuses_to_start(monkeypatch):
    monkeypatch.setattr(resources, "available", lambda: False)
    with pytest.raises(RuntimeError, match="enable-linger"):
        resources.enforce(required=True)
    assert "OFF" in resources.enforce(required=False)
    assert resources.limited(["x"], "p1") == ["x"] and resources.limited_shell("p1") == ""


# ── disk ──────────────────────────────────────────────────────────────────

def test_disk_use_is_measured_by_size_and_by_count(tmp_path, monkeypatch):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "big").write_bytes(b"x" * 3_000_000)
    assert not resources.over_disk([tmp_path])
    monkeypatch.setattr(resources, "DISK_MB", 2)
    assert resources.over_disk([tmp_path]) or sys.platform == "win32"
    monkeypatch.setattr(resources, "DISK_MB", 3000)
    monkeypatch.setattr(resources, "MAX_FILES", 2)
    assert resources.over_disk([tmp_path])
    assert not resources.over_disk([tmp_path / "missing"])


@real
def test_a_turn_that_fills_the_disk_is_stopped_and_undone(tmp_path, monkeypatch):
    from sparrow.workshop import studio as st

    monkeypatch.setattr(resources, "DISK_MB", 40)
    monkeypatch.setattr(resources, "WATCH_SECONDS", 0.2)
    monkeypatch.setattr(st, "write_patch", lambda cfg: tmp_path / "patch.yml")
    monkeypatch.setattr(st, "runtime_paths", lambda: (tmp_path, tmp_path))
    monkeypatch.setattr(st, "build", lambda cfg, proj: {"ok": True, "log": ""})
    p = _project(tmp_path)
    (p.workspace / "page.txt").write_text("the site")
    store._write_exclude(p)
    subprocess.run(["git", "init", "-q", "--bare", str(p.git_dir)], check=True)
    store.checkpoint(p, "first")

    class S(st.Studio):
        def _launch(self, proj, token):
            return st._Live(N(start_session=lambda name: None, close=lambda: None), None, token)

        def _alive(self, live):
            return True

        def _run(self, live, proj, prompt, emit):
            fill = ("cd %s; echo broken > page.txt; mkdir -p .next; "
                    "for i in 1 2 3 4 5 6 7 8; do head -c 10000000 /dev/urandom > .next/$i; "
                    "head -c 1000000 /dev/urandom > junk$i; done; sleep 30" % proj.workspace)
            r = subprocess.run(resources.limited(["sh", "-c", fill], proj.pid))
            raise RuntimeError(f"the runtime died ({r.returncode})")

    from types import SimpleNamespace as N
    s = S(N(root=tmp_path, idle_seconds=900))
    events = list(s.turn(p, "fill it", "token"))
    assert "filled the site's disk space" in events[-1]["text"]
    assert (p.workspace / "page.txt").read_text() == "the site"
    assert not (p.workspace / "junk1").exists() and not (p.workspace / ".next").exists()
    assert not s.busy("p1") and s._full == set()


# ── what is read whole ────────────────────────────────────────────────────

def test_a_page_too_large_to_read_is_an_error_not_a_full_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "MAX_TEXT", 1000)
    (tmp_path / "a.html").write_text("x" * 1000)
    (tmp_path / "b.html").write_text("x" * 1001)
    assert len(files.read_text(tmp_path, "a.html")) == 1000
    with pytest.raises(OSError):
        files.read_text(tmp_path, "b.html")


def test_a_workspace_too_large_to_send_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "MAX_UNPACKED", 5000)
    (tmp_path / "a").write_bytes(b"\0" * 4000)
    store.pack(tmp_path)
    (tmp_path / "b").write_bytes(b"\0" * 4000)
    with pytest.raises(store.StoreError, match="too large"):
        store.pack(tmp_path)


# ── pictures ──────────────────────────────────────────────────────────────

def _png(w, h):
    out = io.BytesIO()
    Image.new("1", (w, h)).save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize("w,h", [(9000, 9000), (20000, 20000)])
def test_a_small_file_with_too_many_pixels_is_refused(tmp_path, monkeypatch, w, h):
    from types import SimpleNamespace as N

    from sparrow import steps
    data = _png(w, h)
    assert len(data) < 1_000_000
    monkeypatch.setattr(steps, "merged_plan", lambda run: [{"id": "hero", "kind": "photo"}])
    monkeypatch.setattr(steps, "save_plan", lambda run, plan: None)
    with pytest.raises(ValueError, match="too many pixels"):
        steps.record_upload(N(dir=tmp_path), "hero", "big.png", data)
    assert not [f for f in tmp_path.rglob("*") if f.is_file()], "nothing kept"


def test_a_phones_largest_ordinary_photo_is_accepted():
    from sparrow import steps
    assert 8160 * 6120 <= steps.MAX_PIXELS          # 50 megapixels


def test_a_picture_is_made_smaller_before_it_is_repainted():
    from sparrow.agents import curator
    big = curator._workable(_png(8000, 6000))
    with Image.open(io.BytesIO(big)) as im:
        assert im.width * im.height <= curator.SCRUB_PIXELS
        assert abs(im.width / im.height - 8000 / 6000) < 0.01
    small = _png(2880, 1800)
    assert curator._workable(small) is small
