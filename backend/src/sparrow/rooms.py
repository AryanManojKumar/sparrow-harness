"""One container per project, opened when there is work and closed when there is not.

`workshop.client.Workshop` asks here where a project's workshop is. With
SPARROW_ROOMS unset there is one workshop for everybody (WORKSHOP_URL), as
before. With `docker` or `azure` each project gets a room of its own
(`workshop/room.py` is the inside of one).

A room can vanish at any moment and takes its disk with it, so the office keeps
the project: after every change it fetches it whole and stores it here.

    rooms/<pid>/room.json     where the room is and its password, while it is open
    rooms/<pid>/project.tgz   the project as last saved
    rooms/<pid>/site/         its built export, which is what the preview serves
                              while no room is open: looking at a site costs nothing
    rooms/<pid>/about.json    its history and its base path, for the same reason
    rooms/<pid>/unsaved       something changed since the last save
    rooms/<pid>/held          a build or an edit is going on: not to be closed for another

Files, because the office and the gateway are two processes on one machine and
both use rooms. A lock file per project keeps them from opening it twice.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

from sparrow import db
from sparrow.workshop import files, store

ROOT = Path(__file__).resolve().parents[3]
HOME = Path(os.environ.get("SPARROW_ROOMS_DIR") or ROOT / "rooms")
OPEN_WITHIN = 300.0
LOOK_EVERY = 30.0
# A room that will not be saved is not kept for ever: it costs money every hour.
GIVE_UP_AFTER = 2 * 3600.0
STUCK_AFTER = 3 * OPEN_WITHIN


class RoomError(RuntimeError):
    """No room could be had. The text is for the owner of the site."""


@dataclass(frozen=True)
class Room:
    name: str
    url: str
    token: str
    opened_at: float


_NONE = Room("", "", "", 0.0)


def kind() -> str:
    return (os.environ.get("SPARROW_ROOMS") or "").strip().lower()


def on() -> bool:
    return kind() in ("docker", "azure")


def most() -> int:
    """Rooms open at once, for everybody: the ceiling on what this can cost."""
    try:
        return max(1, int(os.environ.get("SPARROW_MAX_ROOMS") or 5))
    except ValueError:
        return 1


def idle_after() -> float:
    try:
        return max(60.0, float(os.environ.get("SPARROW_ROOM_IDLE_MIN") or 5) * 60)
    except ValueError:
        return 300.0


def folder(pid: str) -> Path:
    return HOME / store.valid_pid(pid)


def room_name(pid: str) -> str:
    # Both Docker and Azure take 32 characters of a-z, 0-9 and "-".
    return f"room-{hashlib.sha256(pid.encode()).hexdigest()[:20]}"


# ── one at a time per project, across processes ─────────────────────────────

_threads: dict[str, threading.RLock] = {}
_guard = threading.Lock()
_held = threading.local()


@contextlib.contextmanager
def _alone(key: str, wait: bool = True) -> Iterator[None]:
    """Hold `key` against every thread and process. May be taken again inside.
    With `wait` off, BlockingIOError when somebody else has it."""
    with _guard:
        mine = _threads.setdefault(key, threading.RLock())
    if not mine.acquire(blocking=wait):
        raise BlockingIOError(key)
    try:
        depth = getattr(_held, "depth", None)
        if depth is None:
            depth = _held.depth = {}
        if depth.get(key) or os.name == "nt":       # Windows: one process, tests only
            yield
            return
        import fcntl
        HOME.mkdir(parents=True, exist_ok=True)
        with open(HOME / f".{key}.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            depth[key] = 1
            try:
                yield
            finally:
                depth.pop(key)
    finally:
        mine.release()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    part.replace(path)


def _read(path: Path) -> dict:
    try:
        said = json.loads(path.read_text(encoding="utf-8"))
        return said if isinstance(said, dict) else {}
    except (OSError, ValueError):
        return {}


# ── where rooms come from ───────────────────────────────────────────────────

def _settings(pid: str, token: str) -> dict[str, str]:
    llm = os.environ.get("SPARROW_ROOM_LLM_URL", "").strip()
    if not llm:
        raise RoomError("SPARROW_ROOM_LLM_URL is not set: the agent has no way to the model")
    return {"WORKSHOP_ROOM": pid, "WORKSHOP_TOKEN": token, "WORKSHOP_LLM_URL": llm}


class Docker:
    """Rooms on this machine. For a laptop, and to test all of this without a cloud."""

    def _run(self, *args: str, env: dict | None = None) -> str:
        r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120,
                           env={**os.environ, "MSYS_NO_PATHCONV": "1", **(env or {})})
        if r.returncode != 0:
            raise RoomError(f"docker {args[0]}: {r.stderr.strip()[-300:]}")
        return r.stdout.strip()

    def start(self, name: str, settings: dict[str, str]) -> str:
        self.stop(name)
        names = [x for k in settings for x in ("-e", k)]       # values not in the command line
        self._run("run", "-d", "--name", name, "--label", "sparrow-room=1",
                  "--cpus", os.environ.get("SPARROW_ROOM_CPU") or "2",
                  "--memory", "4g", "--memory-swap", "4g", "--pids-limit", "2000",
                  "--add-host", "host.docker.internal:host-gateway",
                  "-p", "127.0.0.1::8100", *names,
                  os.environ.get("SPARROW_ROOM_IMAGE") or "sparrow-room", env=settings)
        return "http://" + self._run("port", name, "8100/tcp").splitlines()[0]

    def stop(self, name: str) -> None:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=120)

    def names(self) -> set[str]:
        return set(self._run("ps", "-a", "--filter", "label=sparrow-room=1",
                             "--format", "{{.Names}}").split())


class Azure:
    """Rooms as Azure Container Apps, one app each, made and deleted over its API
    with the office machine's own identity (which may do only that, in one
    resource group). A room gets no identity, and answers only the office's address."""

    API = "2024-03-01"

    def __init__(self) -> None:
        self.env = self._need("SPARROW_ROOM_ENVIRONMENT")       # its full resource id
        self.group = self.env.split("/providers/")[0]
        self.region = self._need("SPARROW_ROOM_REGION")
        self.image = self._need("SPARROW_ROOM_IMAGE")
        self.office = self._need("SPARROW_OFFICE_PUBLIC_IP")
        self._token = ("", 0.0)

    @staticmethod
    def _need(key: str) -> str:
        value = os.environ.get(key, "").strip()
        if not value:
            raise RoomError(f"{key} is not set (RUNNING.md)")
        return value

    def _call(self, method: str, path: str, body: dict | None = None) -> httpx.Response:
        if self._token[1] < time.time() + 300:
            said = httpx.get("http://169.254.169.254/metadata/identity/oauth2/token",
                             params={"api-version": "2018-02-01",
                                     "resource": "https://management.azure.com/"},
                             headers={"Metadata": "true"}, timeout=10).raise_for_status().json()
            self._token = (said["access_token"], float(said["expires_on"]))
        return httpx.request(method, f"https://management.azure.com{path}",
                             params={"api-version": self.API}, json=body, timeout=60,
                             headers={"Authorization": f"Bearer {self._token[0]}"})

    def _app(self, name: str = "") -> str:
        return f"{self.group}/providers/Microsoft.App/containerApps" + (f"/{name}" if name else "")

    def body(self, settings: dict[str, str]) -> dict:
        cpu = float(os.environ.get("SPARROW_ROOM_CPU") or 2)
        hidden = [{"name": "token", "value": settings["WORKSHOP_TOKEN"]}]
        config: dict = {
            "activeRevisionsMode": "Single",
            "ingress": {"external": True, "targetPort": 8100, "transport": "http",
                        "allowInsecure": False,
                        "ipSecurityRestrictions": [{"name": "office", "action": "Allow",
                                                    "ipAddressRange": f"{self.office}/32"}]},
        }
        # A read-only name and password for the image, when it is not public.
        if user := os.environ.get("SPARROW_ROOM_REGISTRY_USER", "").strip():
            hidden.append({"name": "registry", "value": self._need("SPARROW_ROOM_REGISTRY_PASSWORD")})
            config["registries"] = [{"server": self.image.split("/")[0], "username": user,
                                     "passwordSecretRef": "registry"}]
        config["secrets"] = hidden
        env = [{"name": k, "secretRef": "token"} if k == "WORKSHOP_TOKEN"
               else {"name": k, "value": v} for k, v in settings.items()]
        return {
            "location": self.region, "identity": {"type": "None"}, "tags": {"sparrow-room": "1"},
            "properties": {
                "environmentId": self.env, "configuration": config,
                "template": {
                    "containers": [{"name": "room", "image": self.image, "env": env,
                                    "resources": {"cpu": cpu, "memory": f"{cpu * 2:g}Gi"}}],
                    # Never to zero by itself: that would end a build nobody is
                    # watching. The office deletes the room instead.
                    "scale": {"minReplicas": 1, "maxReplicas": 1}}}}

    def start(self, name: str, settings: dict[str, str]) -> str:
        r = self._call("PUT", self._app(name), self.body(settings))
        end = time.time() + OPEN_WITHIN
        while time.time() < end:
            if r.status_code >= 400 and r.status_code != 429:
                raise RoomError(f"Azure refused the room: {r.status_code} {r.text[:300]}")
            said = r.json().get("properties", {}) if r.status_code < 300 else {}
            if said.get("provisioningState") == "Succeeded":
                return "https://" + said["configuration"]["ingress"]["fqdn"]
            if said.get("provisioningState") == "Failed":
                raise RoomError("Azure could not start the room")
            time.sleep(3)
            r = self._call("GET", self._app(name))
        raise RoomError("the room took too long to start")

    def stop(self, name: str) -> None:
        r = self._call("DELETE", self._app(name))
        if r.status_code >= 400 and r.status_code != 404:
            raise RoomError(f"Azure did not close the room: {r.status_code}")

    def names(self) -> set[str]:
        r = self._call("GET", self._app())
        if r.status_code >= 400:
            raise RoomError(f"Azure did not list the rooms: {r.status_code}")
        return {a["name"] for a in r.json().get("value", [])
                if (a.get("tags") or {}).get("sparrow-room")}


_driver: Docker | Azure | None = None


def driver() -> Docker | Azure:
    global _driver
    if _driver is None:
        _driver = Azure() if kind() == "azure" else Docker()
    return _driver


# ── opening ─────────────────────────────────────────────────────────────────

def _client(room: Room, timeout: float) -> httpx.Client:
    return httpx.Client(base_url=room.url, timeout=httpx.Timeout(timeout, connect=10),
                        headers={"authorization": f"Bearer {room.token}"})


def _answers(room: Room, timeout: float = 5) -> bool:
    try:
        with _client(room, timeout) as c:
            # Past the password, so another room on a reused address does not count.
            return c.get("/projects/x").status_code in (200, 404)
    except httpx.HTTPError:
        return False


def current(pid: str) -> Room | None:
    """The project's room if one is open, without asking it."""
    said = _read(folder(pid) / "room.json")
    try:
        return Room(**said) if said else None
    except TypeError:
        return None


def everyone() -> list[str]:
    return [p.parent.name for p in HOME.glob("*/room.json")]


def used(pid: str) -> None:
    """Somebody needed the room just now (its record's date is when)."""
    with contextlib.suppress(OSError):
        os.utime(folder(pid) / "room.json")


def _forget(pid: str) -> None:
    (folder(pid) / "room.json").unlink(missing_ok=True)
    db.room_closed(pid)


def _take_place(pid: str, token: str) -> bool:
    """Counted before it exists, so that two cannot both be the last one."""
    with _alone("_count"):
        if len(everyone()) >= most():
            return False
        if db.room_opens(pid, most()) is False:
            db.rooms_are(everyone())            # a room closed while the database was away
            if db.room_opens(pid, most()) is False:
                return False
        _write(folder(pid) / "room.json",
               json.dumps(asdict(Room(room_name(pid), "", token, time.time()))))
        return True


def _make_place(pid: str) -> bool:
    """Close the room that was longest without use, if one has no job in it. Its
    project is saved, and opens again when its owner comes back."""
    ages = []
    for other in everyone():
        d = folder(other)
        with contextlib.suppress(OSError):
            if other != pid and not (d / "held").is_file() and (current(other) or _NONE).url:
                ages.append(((d / "room.json").stat().st_mtime, other))
    for _, other in sorted(ages):
        # Never waits for another's lock while holding one: two could for ever.
        with contextlib.suppress(OSError, RoomError, httpx.HTTPError):
            if close(other, wait=False):
                return True
    return False


def hold(pid: str) -> None:
    """A job on this project begins: its room is not given to anybody else, also
    while the job is thinking and does not use it."""
    if on():
        with contextlib.suppress(OSError):
            folder(pid).mkdir(parents=True, exist_ok=True)
            (folder(pid) / "held").touch()


def release(pid: str) -> None:
    with contextlib.suppress(OSError):
        (folder(pid) / "held").unlink(missing_ok=True)


_checked: dict[str, float] = {}


def enter(pid: str) -> Room:
    """The project's room: the one there is, or a new one with the project in it."""
    d = folder(pid)
    with _alone(pid):
        room = current(pid)
        if room is not None:
            if time.monotonic() - _checked.get(room.token, -99) < 20 or _answers(room):
                _checked[room.token] = time.monotonic()
                used(pid)
                return room
            _forget(pid)                                    # gone, and its disk with it
            (d / "unsaved").unlink(missing_ok=True)
        token = secrets.token_urlsafe(32)
        settings = _settings(pid, token)
        while not _take_place(pid, token):
            if not _make_place(pid):
                raise RoomError("Every workspace is in use right now. Please try again in a "
                                "few minutes.")
        try:
            room = Room(room_name(pid), driver().start(room_name(pid), settings), token, time.time())
            end = time.monotonic() + OPEN_WITHIN
            while not _answers(room):
                if time.monotonic() > end:
                    raise RoomError("the workspace did not start in time")
                time.sleep(0.5)
            if (d / "project.tgz").is_file():
                with _client(room, 600) as c, (d / "project.tgz").open("rb") as f:
                    r = c.put(f"/projects/{pid}/saved", content=iter(lambda: f.read(1 << 20), b""))
                    if r.status_code >= 400:
                        raise RoomError(f"the saved site could not be opened: {r.text[:200]}")
        except BaseException:
            _forget(pid)
            with contextlib.suppress(Exception):
                driver().stop(room_name(pid))
            raise
        _write(d / "room.json", json.dumps(asdict(room)))
        _checked[token] = time.monotonic()
        return room


def ready(pid: str, spare: int = 0) -> bool:
    """Open the project's room in the background, because it is about to be needed.
    Never an error, and never renews one that is open. `spare`: places to leave
    for real work."""
    if not on() or current(pid) is not None or len(everyone()) + spare >= most():
        return False

    def go() -> None:
        try:
            enter(pid)
        except Exception as e:  # noqa: BLE001 — whoever really needs it tries again, and says so
            print(f"rooms: {pid} was not opened early: {type(e).__name__}: {e}", flush=True)

    threading.Thread(target=go, name=f"room:{pid}", daemon=True).start()
    return True


# ── keeping ─────────────────────────────────────────────────────────────────

def changed(pid: str) -> None:
    d = folder(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "unsaved").write_text(secrets.token_hex(8))


def saved(pid: str) -> bool:
    return (folder(pid) / "project.tgz").is_file()


_BASE = re.compile(r"basePath:\s*[\"']([^\"']+)[\"']")


def save(pid: str) -> bool:
    """Fetch the project from its room and keep it. False: not now (a turn is
    running, or there is no room). What was kept before stays until then."""
    d = folder(pid)
    with _alone(pid):
        room = current(pid)
        if room is None or not room.url:
            return False
        try:
            mark = (d / "unsaved").read_text()
        except OSError:
            mark = ""
        part = d / ".project.part"
        try:
            with _client(room, 600) as c:
                with c.stream("GET", f"/projects/{pid}/saved") as r:
                    if r.status_code != 200:
                        return False
                    size = 0
                    with part.open("wb") as f:
                        for piece in r.iter_bytes(1 << 20):
                            size += len(piece)
                            if size > store.MAX_SAVED:
                                raise RoomError("the project is too large to save")
                            f.write(piece)
                history = c.get(f"/projects/{pid}/checkpoints")
                about = {"checkpoints": history.json() if history.status_code == 200 else []}
                with contextlib.suppress(httpx.HTTPError):
                    picture = c.get(f"/projects/{pid}/still")
                    if picture.status_code == 200 and len(picture.content) < 5_000_000:
                        (d / "still.jpg").write_bytes(picture.content)
            base = _unpack_site(part, d)
        except (httpx.HTTPError, tarfile.TarError, EOFError, OSError):
            part.unlink(missing_ok=True)
            return False
        about["base"] = base
        part.replace(d / "project.tgz")
        _write(d / "about.json", json.dumps(about))
        # Only if nothing changed while it was being fetched.
        with contextlib.suppress(OSError):
            if (d / "unsaved").read_text() == mark:
                (d / "unsaved").unlink()
        return True


def _unpack_site(archive: Path, d: Path) -> str:
    """The built export out of `archive`, into `site/`. Returns its base path.

    A room is not trusted, and neither is what it sends: ordinary files only, and
    only below `workspace/out`.
    """
    new, base, total = d / ".site.new", "", 0
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir(parents=True)
    with tarfile.open(archive, "r:gz") as tar:
        for m in tar:
            if not m.isfile():
                continue
            total += m.size
            if total > store.MAX_SAVED:
                raise tarfile.TarError("too large")
            if m.name == "workspace/next.config.ts" and m.size < 200_000:
                found = _BASE.search(tar.extractfile(m).read().decode("utf-8", "replace"))
                base = found.group(1).rstrip("/") if found else ""
            elif m.name.startswith("workspace/out/"):
                m.name = m.name.removeprefix("workspace/")
                tar.extract(m, new, filter="data")
    old = d / ".site.old"
    shutil.rmtree(old, ignore_errors=True)
    if (d / "site").is_dir():
        (d / "site").rename(old)
    new.rename(d / "site")
    shutil.rmtree(old, ignore_errors=True)
    return base


def close(pid: str, whatever: bool = False, wait: bool = True) -> bool:
    """Save what changed and give the room back. False: it is busy, or it could
    not be saved. `whatever`: give it back all the same."""
    with _alone(pid, wait):
        room = current(pid)
        if room is None:
            return True
        d = folder(pid)
        if room.url and not whatever and _answers(room):
            try:
                with _client(room, 20) as c:
                    if c.get(f"/projects/{pid}").json().get("busy"):
                        return False
            except (httpx.HTTPError, ValueError):
                return False
            if (d / "unsaved").is_file() and not save(pid):
                return False
        driver().stop(room.name)
        _forget(pid)
        return True


# ── with no room open ───────────────────────────────────────────────────────

def about(pid: str) -> dict:
    return _read(folder(pid) / "about.json")


def kept_still(pid: str) -> bytes | None:
    try:
        return (folder(pid) / "still.jpg").read_bytes()
    except OSError:
        return None


def kept_pages(pid: str) -> list[str]:
    return store.routes(folder(pid) / "site" / "out")


def kept_links(pid: str) -> list[dict]:
    return store.broken_links(folder(pid) / "site" / "out", about(pid).get("base", ""))


_RANGE = re.compile(r"bytes=(\d*)-(\d*)$")


def kept_file(pid: str, path: str, range_: str | None = None) -> httpx.Response:
    """One file of the built site, answered as the room would have."""
    try:
        f, name = files.open_page(folder(pid) / "site", f"out/{path}")
    except OSError:
        return httpx.Response(404, json={"detail": "not built"})
    kind_ = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with f:
        size = os.fstat(f.fileno()).st_size
        asked = _RANGE.match(range_ or "")
        if not asked or asked.groups() == ("", ""):
            return httpx.Response(200, content=f.read(), headers={"content-type": kind_})
        first, last = asked.groups()
        start = int(first) if first else max(0, size - int(last))
        end = min(size - 1, int(last)) if first and last else size - 1
        if start > end or start >= size:
            return httpx.Response(416, headers={"content-range": f"bytes */{size}"})
        f.seek(start)
        return httpx.Response(206, content=f.read(end - start + 1), headers={
            "content-type": kind_, "content-range": f"bytes {start}-{end}/{size}"})


# ── the caretaker ───────────────────────────────────────────────────────────

def tidy() -> None:
    """Save what changed, close what nobody uses, and delete rooms nobody knows
    of: a forgotten room costs money for ever."""
    for pid in everyone():
        d = folder(pid)
        room = current(pid)
        if room is None:
            continue
        try:
            if not room.url:            # being opened, or the office died doing it
                if time.time() - room.opened_at > STUCK_AFTER:
                    close(pid, whatever=True)
                continue
            idle = time.time() - (d / "room.json").stat().st_mtime
            if idle > GIVE_UP_AFTER:
                from sparrow import alerts
                if not close(pid) and close(pid, whatever=True):
                    alerts.notify(f"room:{pid}", "A workspace was closed without saving",
                                  f"{pid}: it could not be saved for two hours. The last saved "
                                  "version of the site is kept.")
            elif idle > idle_after():
                close(pid)
            elif (d / "unsaved").is_file():
                save(pid)
        except (OSError, RoomError, httpx.HTTPError) as e:
            print(f"rooms: {pid}: {type(e).__name__}: {e}", flush=True)
    with _alone("_count"):
        known = {room_name(p) for p in everyone()}
        stray = driver().names() - known
    for name in stray:
        print(f"rooms: closing {name}, which no project has", flush=True)
        driver().stop(name)


def look_after() -> None:
    """Run `tidy` for ever, in the office only."""
    def loop() -> None:
        while True:
            time.sleep(LOOK_EVERY)
            try:
                tidy()
            except Exception as e:  # noqa: BLE001 — the next round may work
                print(f"rooms: {type(e).__name__}: {e}", flush=True)

    if on():
        for f in HOME.glob("*/held"):       # by a job that ended with the last office
            f.unlink(missing_ok=True)
        threading.Thread(target=loop, name="rooms", daemon=True).start()
