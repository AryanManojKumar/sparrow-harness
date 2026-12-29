"""One container per project (`sparrow.rooms`), with a real workshop behind real
HTTP in place of each container. The container itself: deploy/room/check.py."""
from __future__ import annotations

import io
import socket
import tarfile
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn

from sparrow import reader, rooms, specimen
from sparrow.workshop import room, store
from sparrow.workshop.app import create_app
from sparrow.workshop.client import Workshop, WorkshopError
from sparrow.workshop.config import WorkshopConfig


class Studio:
    """Holds no agent; a turn writes one file."""

    def __init__(self, cfg):
        self.cfg, self.running = cfg, False
        self.pauses = []            # seconds of silence before each further event

    def busy(self, pid):
        return self.running

    def forget(self, pid):
        pass

    def restore(self, proj, cid=None):
        return store.undo(proj) if cid is None else store.restore(proj, cid, f"Restored {cid}")

    def turn(self, proj, message, token, look=True, fresh=False):
        (proj.workspace / "said.txt").write_text(message)
        for n, pause in enumerate(self.pauses):
            yield {"kind": "tool", "n": n}
            time.sleep(pause)
        yield {"kind": "done", "checkpoint": store.checkpoint(proj, message)}


class Pretend:
    """The container driver. A stopped room loses its disk, as a real one does."""

    def __init__(self, tmp):
        self.tmp, self.up, self.started = tmp, {}, 0

    def start(self, name, settings):
        self.started += 1
        root = self.tmp / f"disk{self.started}"
        deps = self.tmp / "deps"
        cfg = WorkshopConfig(root=root, token=settings["WORKSHOP_TOKEN"], deps=deps,
                             node=self.tmp, llm_url=settings["WORKSHOP_LLM_URL"])
        studio = Studio(cfg)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(cfg, studio), port=port, log_level="error"))
        threading.Thread(target=server.run, daemon=True).start()
        self.up[name] = (server, studio)
        return f"http://127.0.0.1:{port}"

    def stop(self, name):
        if name in self.up:
            self.up.pop(name)[0].should_exit = True
            time.sleep(0.3)

    def names(self):
        return set(self.up)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARROW_ROOMS", "docker")
    monkeypatch.setenv("SPARROW_ROOM_LLM_URL", "http://127.0.0.1:1/llm/v1")
    monkeypatch.setenv("SPARROW_MAX_ROOMS", "2")
    monkeypatch.setattr(rooms, "HOME", tmp_path / "rooms")
    made = Pretend(tmp_path)
    monkeypatch.setattr(rooms, "_driver", made)
    yield made
    for name in list(made.up):
        made.stop(name)


@pytest.fixture
def site(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "package.json").write_text("{}")
    (ws / "next.config.ts").write_text('export default {basePath: "/projects/a/preview"}')
    return ws


def _built(world, pid):
    """What `next build` would leave."""
    disk = world.tmp / f"disk{world.started}" / pid / "workspace" / "out"
    (disk / "about").mkdir(parents=True)
    (disk / "index.html").write_text("<a href='/projects/a/preview/about/'>x</a>")
    (disk / "about" / "index.html").write_text("about")
    (disk / "film.mp4").write_bytes(bytes(range(100)))


def test_a_site_outlives_its_room(world, site):
    ws = Workshop()
    assert ws.info("a") == {"exists": False, "busy": False, "has_preview": False}
    assert world.started == 0                       # asking opened nothing
    ws.push("a", site)
    _built(world, "a")
    list(ws.turn("a", "make it blue", "t"))
    assert rooms.close("a")
    assert not world.up

    # Looking costs nothing.
    assert ws.preview("a", "").text.startswith("<a")
    assert ws.preview("a", "about/").text == "about"
    assert ws.pages("a") == ["/", "/about/"]
    assert ws.links("a") == []
    assert [c["message"] for c in ws.checkpoints("a")] == ["make it blue", store.IMPORTED]
    assert ws.info("a") == {"exists": True, "busy": False, "has_preview": True}
    assert not ws.cancel("a")
    assert world.started == 1

    # Changing it opens a new room, with everything back in it.
    ws.undo("a")
    assert world.started == 2
    disk = world.tmp / "disk2" / "a"
    assert not (disk / "workspace" / "said.txt").exists()
    assert (disk / "workspace" / "out" / "about" / "index.html").read_text() == "about"
    assert ws.checkpoints("a")[0]["message"] == "Undid: make it blue"


def test_a_room_that_vanished_is_replaced(world, site):
    ws = Workshop()
    ws.push("a", site)
    list(ws.turn("a", "one", "t"))
    world.stop(rooms.room_name("a"))
    rooms._checked.clear()
    assert [c["message"] for c in ws.checkpoints("a")] == ["one", store.IMPORTED]
    assert world.started == 2


def test_rooms_are_counted_and_each_has_its_own_password(world, site):
    ws = Workshop()
    ws.push("a", site)
    ws.push("b", site)
    a, b = rooms.current("a"), rooms.current("b")
    assert a.token != b.token and a.url != b.url
    rooms.hold("a")
    rooms.hold("b")
    with pytest.raises(WorkshopError) as e:
        ws.push("c", site)
    assert e.value.status == 503 and "in use" in e.value.detail
    assert rooms.current("c") is None
    # Its job is over: it is saved and closed for the next one, and nothing is lost.
    rooms.release("b")
    ws.push("c", site)
    assert set(rooms.everyone()) == {"a", "c"} and rooms.saved("b")
    rooms.release("c")
    ws.put_asset("b", "x.png", b"x")
    assert set(rooms.everyone()) == {"a", "b"}


def test_the_room_longest_without_use_goes_first_and_a_busy_one_stays(world, site):
    ws = Workshop()
    ws.push("a", site)
    ws.push("b", site)
    rooms.os.utime(rooms.folder("a") / "room.json", (1, 1))
    world.up[rooms.room_name("a")][1].running = True
    ws.push("c", site)
    assert set(rooms.everyone()) == {"a", "c"}


def test_two_callers_get_one_room(world, site):
    got = []
    threads = [threading.Thread(target=lambda: got.append(rooms.enter("a").url)) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(set(got)) == 1 and len(got) == 5 and world.started == 1


def test_a_busy_room_is_not_closed(world, site):
    Workshop().push("a", site)
    world.up[rooms.room_name("a")][1].running = True
    rooms.changed("a")
    assert not rooms.close("a")
    assert world.up and (rooms.folder("a") / "unsaved").is_file()


def test_tidy_saves_closes_and_finds_the_forgotten(world, site, monkeypatch):
    ws = Workshop()
    ws.push("a", site)
    ws.put_asset("a", "photo.png", b"new")
    assert (rooms.folder("a") / "unsaved").is_file()
    world.up["room-nobodys"] = world.up[rooms.room_name("a")]
    monkeypatch.setattr(world, "stop", lambda name: world.up.pop(name, None))
    rooms.tidy()
    assert not (rooms.folder("a") / "unsaved").is_file()
    assert set(world.up) == {rooms.room_name("a")}
    monkeypatch.setattr(rooms, "idle_after", lambda: -1.0)
    rooms.tidy()
    assert not world.up
    with tarfile.open(rooms.folder("a") / "project.tgz") as t:
        assert t.extractfile("workspace/public/assets/photo.png").read() == b"new"


def test_a_range_is_answered_as_a_browser_needs(world, site):
    ws = Workshop()
    ws.push("a", site)
    _built(world, "a")
    rooms.changed("a")
    rooms.close("a")
    whole = ws.preview("a", "film.mp4")
    assert (whole.status_code, len(whole.content)) == (200, 100)
    for asked, first, last in (("bytes=0-", 0, 99), ("bytes=10-19", 10, 19), ("bytes=-5", 95, 99),
                               ("bytes=90-500", 90, 99)):
        r = ws.preview("a", "film.mp4", asked)
        assert r.status_code == 206 and r.content == bytes(range(first, last + 1))
        assert r.headers["content-range"] == f"bytes {first}-{last}/100"
    assert ws.preview("a", "film.mp4", "bytes=100-").status_code == 416
    assert ws.preview("a", "nothing.html").status_code == 404


@pytest.mark.parametrize("pid", ["../x", "a/b", "", ".x", "A"])
def test_a_project_id_is_never_a_path(world, pid):
    ws = Workshop()
    for ask in (ws.info, ws.pages, ws.checkpoints, ws.undo, ws.build, ws.cancel):
        with pytest.raises(WorkshopError):
            ask(pid)
    with pytest.raises(WorkshopError):
        ws.preview("a", "../../b/project.tgz")


def _opened():
    """Until every early opening is over: none may outlive its test."""
    for t in threading.enumerate():
        if t.name.startswith("room:"):
            t.join(30)
            assert not t.is_alive()


def test_a_room_can_be_ready_before_it_is_needed(world, monkeypatch):
    assert rooms.ready("a")
    _opened()
    assert rooms.current("a").url
    was = (rooms.folder("a") / "room.json").stat().st_mtime
    assert not rooms.ready("a")                     # open: not asked for again, nor kept longer
    assert (rooms.folder("a") / "room.json").stat().st_mtime == was
    assert rooms.enter("a") == rooms.current("a") and world.started == 1
    assert not rooms.ready("b", spare=1)            # the last place is for real work
    assert rooms.ready("b")
    _opened()
    assert len(world.up) == 2
    assert not rooms.ready("c")


def test_a_room_that_cannot_open_early_troubles_nobody(world, monkeypatch):
    def broken(*a):
        raise rooms.RoomError("no")
    monkeypatch.setattr(world, "start", broken)
    assert rooms.ready("a")
    _opened()
    assert rooms.current("a") is None
    monkeypatch.setenv("SPARROW_ROOMS", "")
    assert not rooms.ready("a")


def test_writing_a_request_opens_one_room_per_person(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import sparrow.api as api
    for pid in ("a", "b", "c"):
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "blackboard.json").write_text("{}")
        if pid != "c":
            (tmp_path / pid / "studio.json").write_text("{}")
    opened, cap = [], [False]
    monkeypatch.setattr(api, "PROJECTS", tmp_path)
    monkeypatch.setattr(api, "_EARLY", {})
    monkeypatch.setattr(api, "_past_cap", lambda user: cap[0])
    monkeypatch.setattr(rooms, "on", lambda: True)
    monkeypatch.setattr(rooms, "current", lambda pid: pid if pid in opened else None)
    monkeypatch.setattr(rooms, "ready", lambda pid, spare=0: opened.append(pid) or True)
    client = TestClient(api.app)

    def ask(pid):
        assert client.post(f"/v1/projects/{pid}/studio/room").status_code == 204
        return list(opened)
    assert ask("c") == []               # nothing to edit yet
    cap[0] = True
    assert ask("a") == []               # could not send the request either
    cap[0] = False
    assert ask("a") == ["a"]
    assert ask("b") == ["a"]            # one at a time
    opened.clear()
    assert ask("b") == ["b"]


def _visits(monkeypatch, tmp_path, *members, fail=""):
    """Stand in for the browser in the room: it answers with `members`."""
    asked = []

    def visit(root, ask):
        asked.append(ask)
        if fail:
            raise RuntimeError(fail)
        _tar(tmp_path / "answer.tgz", *members)
        with tarfile.open(tmp_path / "answer.tgz") as t:      # the real one is not zipped
            out = io.BytesIO()
            with tarfile.open(fileobj=out, mode="w") as plain:
                for m in t:
                    plain.addfile(m, t.extractfile(m) if m.isreg() else None)
        out.seek(0)
        return out
    monkeypatch.setattr(room, "visit", visit)
    return asked


def test_a_reference_site_is_read_in_the_room(world, monkeypatch, tmp_path):
    mark = "\\u0000OUT\\u0000"
    raw = ('{"url": "http://other", "title": "t", "ok": true, "bands": [], "register": {"dark": false,'
           '"dark_share": 0, "video": 1, "canvas": 1, "code_blocks": 0, "product_images": 0,'
           f'"videos": [{{"frame": "{mark}/a.png"}}], "canvases": [{{"frame": "/etc/passwd"}}]}}}}')
    asked = _visits(monkeypatch, tmp_path, ("result.json", tarfile.REGTYPE, raw.encode()),
                    ("a.png", tarfile.REGTYPE, b"png"), ("run.py", tarfile.REGTYPE, b"x"),
                    ("../up.png", tarfile.REGTYPE, b"x"), ("b.png", tarfile.SYMTYPE, "/etc/passwd"))
    out = tmp_path / "got" / "sources"
    r = reader.read("https://asked.example", out, pid="a")
    assert r.ok, r.error
    assert r.url == "https://asked.example" and asked[0]["url"] == "https://asked.example"
    assert [p.name for p in out.iterdir()] == ["a.png"] and not (tmp_path / "got/up.png").exists()
    assert rooms.Path(r.register.videos[0]["frame"]) == out / "a.png"
    assert r.register.canvases[0]["frame"] is None
    # The room holds no site yet, so there is nothing to save, and it still closes.
    assert not Workshop().info("a")["exists"]
    assert rooms.close("a") and not world.up


def test_the_design_pictures_are_drawn_in_the_room(world, monkeypatch, tmp_path):
    _visits(monkeypatch, tmp_path, ("result.json", tarfile.REGTYPE, b"{}"),
            ("direction-0.png", tarfile.REGTYPE, b"png"), ("extra.png", tarfile.REGTYPE, b"x"))
    made = specimen.render({"direction-0": "<p>", "direction-1": "<p>"}, tmp_path / "s", pid="a")
    assert [m.name for m in made] == ["direction-0"]
    assert [p.name for p in (tmp_path / "s").iterdir()] == ["direction-0.png"]


def test_a_failed_read_is_the_site_s_and_no_room_is_ours(world, monkeypatch, tmp_path):
    _visits(monkeypatch, tmp_path, fail="the page took too long")
    r = reader.read("https://x.example", tmp_path / "o", pid="a")
    assert not r.ok and "too long" in r.error
    rooms.enter("b")
    rooms.hold("a")
    rooms.hold("b")
    with pytest.raises(WorkshopError, match="in use"):
        reader.read("https://x.example", tmp_path / "o", pid="c")


def test_a_room_is_not_closed_while_it_reads(world, monkeypatch):
    rooms.enter("a")
    monkeypatch.setattr(room, "_visits", {2000})
    assert not rooms.close("a")
    monkeypatch.setattr(room, "_visits", set())
    assert rooms.close("a")


def test_a_room_whose_opening_was_cut_short_is_given_back(world, monkeypatch):
    rooms._write(rooms.folder("a") / "room.json", rooms.json.dumps(
        {"name": rooms.room_name("a"), "url": "", "token": "t", "opened_at": time.time()}))
    rooms.tidy()
    assert rooms.everyone() == ["a"]                # may still be opening
    assert not Workshop().info("a")["exists"]       # and nobody waits for it to look
    monkeypatch.setattr(rooms, "STUCK_AFTER", -1.0)
    rooms.tidy()
    assert rooms.everyone() == []


def _tar(path, *members):
    with tarfile.open(path, "w:gz") as t:
        for name, kind, data in members:
            m = tarfile.TarInfo(name)
            m.type = kind
            if kind == tarfile.REGTYPE:
                m.size = len(data)
                t.addfile(m, io.BytesIO(data))
            else:
                m.linkname = data
                t.addfile(m)


def test_what_a_room_sends_is_not_trusted(tmp_path):
    d = tmp_path / "p"
    d.mkdir()
    bad = tmp_path / "bad.tgz"
    _tar(bad, ("workspace/out/index.html", tarfile.REGTYPE, b"ok"),
         ("workspace/out/link", tarfile.SYMTYPE, "/etc/passwd"),
         ("workspace/out/hard", tarfile.LNKTYPE, "workspace/out/index.html"),
         ("workspace/secret.txt", tarfile.REGTYPE, b"not shown"),
         ("about.json", tarfile.REGTYPE, b"{}"))
    rooms._unpack_site(bad, d)
    assert [p.name for p in (d / "site").rglob("*") if not p.is_dir()] == ["index.html"]
    _tar(bad, ("workspace/out/../../../gone.txt", tarfile.REGTYPE, b"no"))
    with pytest.raises(tarfile.TarError):
        rooms._unpack_site(bad, d)
    assert not (tmp_path / "gone.txt").exists() and (d / "site/out/index.html").is_file()


def test_the_azure_room_has_no_identity_and_one_caller(monkeypatch):
    for k, v in {"SPARROW_ROOM_ENVIRONMENT": "/subscriptions/s/resourceGroups/g/providers/x/y",
                 "SPARROW_ROOM_REGION": "centralindia", "SPARROW_ROOM_IMAGE": "r.io/room:1",
                 "SPARROW_OFFICE_PUBLIC_IP": "203.0.113.9"}.items():
        monkeypatch.setenv(k, v)
    body = rooms.Azure().body({"WORKSHOP_ROOM": "a", "WORKSHOP_TOKEN": "hush", "WORKSHOP_LLM_URL": "u"})
    assert body["identity"] == {"type": "None"}
    p = body["properties"]
    assert p["configuration"]["ingress"]["ipSecurityRestrictions"][0]["ipAddressRange"] == "203.0.113.9/32"
    assert p["configuration"]["ingress"]["allowInsecure"] is False
    box = p["template"]["containers"][0]
    assert box["resources"] == {"cpu": 2.0, "memory": "4Gi"}
    assert "hush" not in str(p["template"])


# ── a turn whose connection goes (the first full build on Azure, 2026-12-28) ──

@pytest.fixture
def slow(world, site, monkeypatch):
    """A room whose next turn is silent for a while between its events."""
    from sparrow.workshop import client
    monkeypatch.setattr(client, "time", SimpleNamespace(
        monotonic=time.monotonic, sleep=lambda s: time.sleep(min(s, 0.05))))
    ws = Workshop()
    ws.push("a", site)
    world.up[rooms.room_name("a")][1].pauses = [0, 1.5, 0]
    asked = []
    real = Workshop._same_client
    monkeypatch.setattr(Workshop, "_same_client",
                        lambda self, pid: asked.append(pid) or real(self, pid))
    ws.asked = asked
    return ws


def test_a_turn_cut_off_in_silence_is_heard_to_its_end(slow, monkeypatch):
    from sparrow.workshop import app, client
    monkeypatch.setattr(app, "BEAT", 60.0)
    monkeypatch.setattr(client, "SILENCE", 0.4)
    got = list(slow.turn("a", "make it blue", "t"))
    assert [e.get("n") for e in got] == [0, 1, 2, None]     # each once, in order
    assert got[-1]["kind"] == "done" and slow.asked
    assert rooms.saved("a")


def test_a_quiet_turn_keeps_its_connection(slow, monkeypatch):
    from sparrow.workshop import app, client
    monkeypatch.setattr(app, "BEAT", 0.1)
    monkeypatch.setattr(client, "SILENCE", 0.8)
    got = list(slow.turn("a", "make it blue", "t"))
    assert got[-1]["kind"] == "done" and len(got) == 4
    assert not slow.asked


def test_a_turn_whose_room_is_gone_ends_with_an_error_and_opens_no_other(slow, world, monkeypatch):
    from sparrow.workshop import app, client
    monkeypatch.setattr(app, "BEAT", 60.0)
    monkeypatch.setattr(client, "SILENCE", 0.3)
    turn = slow.turn("a", "make it blue", "t")
    next(turn)
    rooms._forget("a")
    left = list(turn)
    assert left[-1]["kind"] == "error" and "lost" in left[-1]["text"]
    assert world.started == 1


def test_a_second_turn_is_refused_while_one_runs(slow, world):
    world.up[rooms.room_name("a")][1].running = True
    with pytest.raises(WorkshopError) as e:
        list(slow.turn("a", "again", "t"))
    assert e.value.status == 409


def test_a_turn_that_dies_without_a_word_is_told_at_once(slow, world, monkeypatch):
    studio = world.up[rooms.room_name("a")][1]
    monkeypatch.setattr(studio, "turn", lambda *a, **k: iter([{"kind": "tool", "n": 0}]))
    got = list(slow.turn("a", "x", "t"))
    assert got[-1]["kind"] == "error" and "stopped before" in got[-1]["text"]
    assert not slow.asked
