"""The website reader must not be a way into this machine or the private network."""
from __future__ import annotations

import http.server
import json
import socket
import sys
import threading
from pathlib import Path

import pytest

from sparrow import egress, reader
from sparrow.scout import Register, SiteExtract

PRIVATE = ["127.0.0.1", "10.1.2.3", "172.17.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
           "168.63.129.16", "0.0.0.0", "224.0.0.1", "255.255.255.255", "::1", "::", "fe80::1%eth0",
           "fd00::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "2002:7f00:1::",
           "64:ff9b::a9fe:a9fe", "64:ff9b:1::7f00:1", "2001:0:4136:e378:8000:63bf:3fff:fdd2", "words"]


@pytest.mark.parametrize("address", PRIVATE)
def test_no_private_address_counts_as_public(address):
    assert not egress.public(address)


@pytest.mark.parametrize("address", ["1.1.1.1", "142.250.1.1", "2606:4700:4700::1111", "::ffff:1.1.1.1"])
def test_ordinary_addresses_do(address):
    assert egress.public(address)


def answers(monkeypatch, *addresses):
    monkeypatch.setattr(egress.socket, "getaddrinfo", lambda h, p, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, p)) for a in addresses])


@pytest.fixture
def secret_server(monkeypatch):
    """Something private listening on this machine, which must never be asked."""
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"SECRET")

        def log_message(self, *a):
            pass

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    monkeypatch.setattr(egress, "PORTS", {80, 443, s.server_port})
    yield s.server_port, seen
    s.shutdown()


def through(door: str, raw: bytes) -> bytes:
    host, port = door.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), 5) as s:
        s.sendall(raw)
        s.settimeout(30)       # Windows asks the network about odd names
        out = b""
        while chunk := s.recv(4096):
            out += chunk
        return out


@pytest.mark.parametrize("name", ["127.0.0.1", "localhost", "[::1]", "2130706433", "0x7f.1", "0"])
def test_the_door_does_not_open_inwards(secret_server, name):
    port, seen = secret_server
    with egress.proxy() as door:
        for raw in (f"CONNECT {name}:{port} HTTP/1.1\r\n\r\n",
                    f"GET http://{name}:{port}/x HTTP/1.1\r\nHost: example.com\r\n\r\n"):
            said = through(door, raw.encode())
            assert said.split()[1] in (b"403", b"502") and b"SECRET" not in said
    assert seen == []


def test_a_name_with_one_private_answer_is_refused(monkeypatch):
    answers(monkeypatch, "1.1.1.1", "127.0.0.1")
    with pytest.raises(egress.Refused):
        egress.dial("rebind.example", 443)


def test_only_web_ports(monkeypatch):
    answers(monkeypatch, "1.1.1.1")
    for port in (22, 25, 6379, 8000):
        with pytest.raises(egress.Refused):
            egress.dial("example.com", port)


def test_it_connects_to_the_address_it_checked(monkeypatch):
    """A name that answers differently the second time is asked only once."""
    asked, dialled = [], []
    monkeypatch.setattr(egress.socket, "getaddrinfo", lambda h, p, **k: asked.append(h) or [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1" if len(asked) == 1 else "127.0.0.1", p))])
    monkeypatch.setattr(egress.socket.socket, "connect", lambda self, where: dialled.append(where))
    egress.dial("rebind.example", 443).close()
    assert asked == ["rebind.example"] and dialled == [("1.1.1.1", 443)]


def test_a_page_cannot_reach_this_machine(secret_server, tmp_path):
    """A real browser, asked every way a page can ask."""
    from playwright.sync_api import sync_playwright

    from sparrow.browser import launch
    port, seen = secret_server
    with egress.proxy() as door, sync_playwright() as pw:
        b = launch(pw, proxy=door)
        page = b.new_page()
        page.set_content(f"""<img src="http://127.0.0.1:{port}/img"><iframe src="http://localhost:{port}/frame"></iframe>
          <script>fetch('http://127.0.0.1:{port}/fetch',{{mode:'no-cors'}}).catch(()=>0);
          try{{new WebSocket('ws://127.0.0.1:{port}/ws')}}catch(e){{}}</script>""")
        page.wait_for_timeout(1500)
        with pytest.raises(Exception):  # noqa: B017 — an http error page or a refused navigation
            r = page.goto(f"http://127.0.0.1:{port}/direct")
            assert r.ok
        b.close()
    assert seen == []


# ── what comes back from the jail ───────────────────────────────────────────

def test_the_jail_shows_no_keys_and_no_network():
    argv = reader.jail_argv(Path("/tmp/work"), ["python"])
    assert "--unshare-all" in argv and "--share-net" not in argv and "--clearenv" in argv
    shown = [argv[i + 1] for i, a in enumerate(argv) if a.startswith(("--ro-bind", "--bind"))]
    root = reader.BACKEND
    assert str(root) not in shown and str(root.parent) not in shown and str(root / ".env") not in shown




def test_files_from_the_jail_are_pictures_and_not_links(tmp_path):
    made, out = tmp_path / "made", tmp_path / "out"
    made.mkdir()
    (made / "a.png").write_bytes(b"png")
    (made / "run.py").write_text("x")
    secret = tmp_path / ".env"
    secret.write_text("KEY=1")
    if sys.platform != "win32":
        (made / "b.png").symlink_to(secret)
    r = Register(dark=False, dark_share=0, video=1, canvas=1, code_blocks=0, product_images=0,
                 videos=[{"frame": str(secret)}], canvases=[{"frame": str(secret)}, {"frame": str(made / "a.png")}])
    raw = json.dumps({"url": "http://other", "title": "t", "ok": True, "bands": [], "register": {
        **{k: v for k, v in vars(r).items() if k not in ("_bands",)}}}).encode()
    got = reader._accept("https://asked.example", raw, made, out)
    assert got.ok, got.error
    assert got.url == "https://asked.example"
    assert sorted(p.name for p in out.iterdir()) == ["a.png"]
    assert got.register.videos[0]["frame"] is None
    assert [c["frame"] for c in got.register.canvases] == [None, str(out / "a.png")]


def test_a_malformed_answer_is_a_failed_read(tmp_path):
    (tmp_path / "made").mkdir()
    r = reader._accept("https://x.example", b'{"ok": "\x80', tmp_path / "made", tmp_path / "out")
    assert isinstance(r, SiteExtract) and not r.ok


def test_a_server_without_a_jail_refuses(monkeypatch, tmp_path):
    monkeypatch.setattr(reader, "jailed", lambda: False)
    monkeypatch.setenv("SPARROW_REQUIRE_ISOLATION", "1")
    with pytest.raises(RuntimeError, match="bubblewrap"):
        reader.read("https://example.com", tmp_path)
    assert not reader.read("file:///etc/passwd", tmp_path).ok
