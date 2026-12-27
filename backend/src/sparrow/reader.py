"""Reads one reference site with the browser locked in a jail of its own.

Any website can end up here, and a browser is the largest thing an attacker can
aim at. The office's machine holds keys and everyone's projects, so on Linux the
whole read runs in bubblewrap: no keys, no projects, an empty environment, and no
network. Its one way out is the socket of `egress.proxy`, which refuses private
addresses. What comes back is checked data and plain picture files, never pickled
objects and never links.

With rooms on (`sparrow.rooms`) the project's own container does the reading
instead, and the office needs no browser at all.

On a laptop without bubblewrap the read runs in this process, through the same
proxy. A server sets SPARROW_REQUIRE_ISOLATION=1 and refuses instead.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from sparrow import egress, rooms
from sparrow.scout import SiteExtract, extract

BACKEND = Path(__file__).resolve().parents[2]
LIMIT_S = 240               # two passes of 90 s, and starting up
RESULT_MAX = 30_000_000
FILE_MAX = 40_000_000
FILES_MAX = 400
KINDS = {".png", ".jpg", ".jpeg", ".webp", ".svg"}


def required() -> bool:
    return os.environ.get("SPARROW_REQUIRE_ISOLATION", "").strip().lower() in {"1", "true", "on"}


def jailed() -> bool:
    return sys.platform == "linux" and shutil.which("bwrap") is not None


def read(url: str, out_dir: Path, *, shots: bool = True, pid: str = "") -> SiteExtract:
    if not url.lower().startswith(("http://", "https://")):
        return SiteExtract(url, "", False, "not a web address")
    if pid and rooms.on():
        return _read_in_room(url, out_dir, shots, pid)
    if jailed():
        return _read_in_jail(url, out_dir, shots)
    if required():
        raise RuntimeError("refusing to open other websites: bubblewrap is not installed "
                           "(deploy/setup-office.sh does it)")
    with egress.proxy() as door:
        return extract(url, out_dir, shots=shots, proxy=door)


def _read_in_room(url: str, out_dir: Path, shots: bool, pid: str) -> SiteExtract:
    import httpx

    from sparrow.workshop.client import Workshop, WorkshopError

    with tempfile.TemporaryDirectory(prefix="sparrow-read-") as tmp:
        made = Path(tmp).resolve()
        try:
            Workshop().visit(pid, {"url": url, "shots": shots}, made)
            result = made / "result.json"
            if not result.is_file() or result.stat().st_size > RESULT_MAX:
                return SiteExtract(url, "", False, "the reader sent no result")
            raw = result.read_bytes()
        except WorkshopError as e:
            if e.status == 503:         # no room to be had: not this site's fault
                raise
            return SiteExtract(url, "", False, f"the reader stopped early ({e.detail[:300]})")
        except httpx.HTTPError as e:
            return SiteExtract(url, "", False, f"the reader stopped early ({type(e).__name__})")
        return _accept(url, raw, made, out_dir)


def _browsers() -> Path:
    return Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
                or Path.home() / ".cache" / "ms-playwright")


def jail_argv(work: Path, command: list[str]) -> list[str]:
    """Everything the reader can see. Pure, so it can be tested and read."""
    python = Path(sys.base_prefix)
    a = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session",
         "--ro-bind", "/usr", "/usr",
         "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
         "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/sbin", "/sbin",
         "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for name in ("fonts", "ssl", "ca-certificates", "alternatives", "localtime", "ld.so.cache"):
        a += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    # `src` and `.venv` one by one: `backend/.env` is their neighbour.
    for p in (BACKEND / "src", Path(sys.prefix), _browsers(),
              *([] if python.is_relative_to("/usr") else [python])):
        a += ["--ro-bind", str(p), str(p)]
    env = {"PATH": "/usr/bin", "HOME": "/tmp", "LANG": "C.UTF-8", "PYTHONUTF8": "1",
           "PYTHONDONTWRITEBYTECODE": "1", "PLAYWRIGHT_BROWSERS_PATH": str(_browsers())}
    a += ["--bind", str(work), str(work), "--clearenv"]
    for k, v in env.items():
        a += ["--setenv", k, v]
    return [*a, "--chdir", str(work), "--", *command]


def _read_in_jail(url: str, out_dir: Path, shots: bool) -> SiteExtract:
    from sparrow.workshop import resources

    with tempfile.TemporaryDirectory(prefix="sparrow-read-") as tmp:
        work = Path(tmp).resolve()
        (work / "out").mkdir()
        ask = json.dumps({"url": url, "shots": shots, "work": str(work)})
        argv = resources.limited(jail_argv(work, [sys.executable, "-m", "sparrow.reader", ask]),
                                 "reader")
        with egress.proxy(work / "door"):
            try:
                r = subprocess.run(argv, capture_output=True, timeout=LIMIT_S)
            except subprocess.TimeoutExpired:
                return SiteExtract(url, "", False, f"timed out after {LIMIT_S}s")
        result = work / "result.json"
        # Written by whatever ran in there: a link would be followed out here.
        if result.is_symlink() or not result.is_file() or result.stat().st_size > RESULT_MAX:
            why = r.stderr[-300:].decode(errors="replace").strip().replace("\n", " ")
            return SiteExtract(url, "", False, f"the reader stopped early ({why or r.returncode})")
        return _accept(url, result.read_bytes(), work / "out", out_dir)


def _accept(url: str, raw: bytes, made: Path, out_dir: Path) -> SiteExtract:
    """Take in what came out of the jail: known fields, and real pictures."""
    from pydantic import TypeAdapter, ValidationError

    from sparrow.source_cache import _OUT, _rewrite

    try:
        found = TypeAdapter(SiteExtract).validate_json(raw)
    except ValidationError as e:
        return SiteExtract(url, "", False, f"the read came back malformed ({e.error_count()} errors)")
    found.url = url
    found = _rewrite(found, _OUT, str(made))
    out_dir.mkdir(parents=True, exist_ok=True)
    taken = set()
    for f in sorted(made.iterdir())[:FILES_MAX]:
        if (not f.is_symlink() and f.is_file() and f.suffix.lower() in KINDS
                and f.stat().st_size <= FILE_MAX):
            shutil.copyfile(f, out_dir / f.name, follow_symlinks=False)
            taken.add(f)
    for b in found.bands:
        if b.shot is not None and b.shot not in taken:
            b.shot = None
    if found.register is not None:
        for v in [*found.register.videos, *found.register.canvases]:
            if v.get("frame") and Path(str(v["frame"])) not in taken:
                v["frame"] = None
    return _rewrite(found, str(made), str(out_dir))


# ── inside the jail, or a room ─────────────────────────────────────────────────────────

def _forward(door: str) -> str:
    """Chromium cannot use a socket file as its proxy. This port, which exists
    only in the jail, passes everything on to it."""
    listener = socket.create_server(("127.0.0.1", 0), backlog=128)

    def carry(client: socket.socket) -> None:
        out = socket.socket(socket.AF_UNIX)
        try:
            out.connect(door)
            egress._pipe(client, out)
        except OSError:
            pass
        finally:
            client.close()
            out.close()

    def accept() -> None:
        while True:
            client, _ = listener.accept()
            threading.Thread(target=carry, args=(client,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return f"http://127.0.0.1:{listener.getsockname()[1]}"


def _inside(ask: dict) -> None:
    from pydantic import TypeAdapter

    from sparrow.source_cache import _OUT, _rewrite

    work = Path(ask["work"])
    if (work / "ask.json").is_file():               # a room (`workshop.room.visit`)
        ask = json.loads((work / "ask.json").read_text(encoding="utf-8"))
        if ask.get("html"):
            from sparrow.specimen import render
            render(ask["html"], work / "out", int(ask["width"]))
            (work / "result.json").write_text("{}")
            return
        door = egress.proxy()
    else:
        door = contextlib.nullcontext(_forward(str(work / "door")))
    with door as proxy:
        found = extract(ask["url"], work / "out", shots=bool(ask["shots"]), proxy=proxy,
                        budget_s=int(ask.get("budget", 90)))
    found = _rewrite(found, str(work / "out"), _OUT)    # the folder means nothing outside
    (work / "result.json").write_bytes(TypeAdapter(SiteExtract).dump_json(found))


if __name__ == "__main__":
    _inside(json.loads(sys.argv[1]))
