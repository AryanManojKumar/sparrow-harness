"""The workshop inside a container that holds one project (a "room").

On a server the jail (`jail.py`) is what keeps one site's code away from the
others. A cloud container gives an ordinary program no namespaces, so bwrap
cannot run there, and the container is the wall instead: one project in it, no
provider key, no cloud identity, a password of its own, thrown away afterwards.

Inside, the workshop runs as root and everything the agent wrote or a page
brought runs as `UID`, which cannot read the workshop's environment (the room's
password), change its code or stop it. The history belongs to a group that only
git is started with, so the agent cannot rewrite what undo goes back to.

`WORKSHOP_ROOM=<project id>` turns this on (`sparrow.rooms` sets it).
"""
from __future__ import annotations

import contextlib
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import BinaryIO

import httpx

UID = 1500
HISTORY = 1501          # the group git gets and the agent does not
VISITORS = 2000         # and up: a user of its own for each page from outside
MAX_PROCESSES = 1000


def name() -> str:
    """The one project of this room; "" when this workshop is not one."""
    return (os.environ.get("WORKSHOP_ROOM") or "").strip()


def limited_user(command: list[str], env: dict[str, str], cwd: Path,
                 history: bool = False, uid: int = UID) -> list[str]:
    """The argv that runs `command` as the limited user with only `env`. Pure.

    `choom`: when memory runs out the kernel ends this, not the workshop.
    """
    groups = ["--groups", str(HISTORY)] if history else ["--clear-groups"]
    return ["choom", "-n", "700", "--", "nice", "-n", "5",
            "prlimit", f"--nproc={MAX_PROCESSES}", "--core=0", "--",
            "setpriv", "--reuid", str(uid), "--regid", str(uid), *groups,
            "--inh-caps=-all", "--bounding-set=-all", "--no-new-privs", "--",
            "env", "-i", "-C", str(cwd), *(f"{k}={v}" for k, v in env.items()), *command]


def _no_identity(address: str) -> bool:
    """Azure sets the address in every container, also in one without an identity
    (measured). So it is asked for one: only a plain "no" counts, and silence or
    any other answer does not."""
    header = os.environ.get("IDENTITY_HEADER") or os.environ.get("MSI_SECRET") or ""
    for _ in range(5):
        with contextlib.suppress(httpx.HTTPError):
            said = httpx.get(address, timeout=5, headers={"X-IDENTITY-HEADER": header},
                             params={"api-version": "2019-08-01",
                                     "resource": "https://management.azure.com/"})
            return said.status_code in (401, 403)
        time.sleep(1)
    return False


def refuse_if_unsafe() -> None:
    """Before the first request: what must be true of the container itself."""
    if (at := os.environ.get("IDENTITY_ENDPOINT") or os.environ.get("MSI_ENDPOINT")) \
            and not _no_identity(at):
        raise RuntimeError("refusing to start: this container was given a cloud identity, "
                           "and the code it runs could use it")
    if os.getuid() != 0:
        raise RuntimeError("refusing to start: a room starts as root, so that the agent can "
                           "be a different user from the workshop")


# ── ownership ───────────────────────────────────────────────────────────────

def give(folder: Path) -> None:
    """Make `folder` and all in it the limited user's. Links are not followed."""
    if not name():
        return
    subprocess.run(["chown", "-R", "-h", f"{UID}:{UID}", str(folder)], check=True, timeout=300)


def lock_history(git_dir: Path) -> None:
    """Out of the agent's reach: git's own files are its user's, and the folder
    they are in can only be entered with the group."""
    if not name():
        return
    subprocess.run(["chown", "-R", "-h", f"{UID}:{HISTORY}", str(git_dir)], check=True, timeout=300)
    os.chown(git_dir, 0, HISTORY)
    os.chmod(git_dir, 0o770)


# ── the shared libraries ────────────────────────────────────────────────────
# A site needs a real `node_modules` in its folder (Next refuses a link that
# leaves it). Copying takes about ten seconds, so it is done while the room
# opens, and moved in when the site arrives. Root's: the agent cannot edit it.

_spare = threading.Lock()


def _deps() -> Path:
    return Path(os.environ["WORKSHOP_DEPS"])


def prepare_libraries(root: Path) -> None:
    spare = root / "_libraries"
    with _spare:
        if not (spare / "node_modules").is_dir():
            shutil.rmtree(spare, ignore_errors=True)
            part = root / "_libraries.part"
            shutil.rmtree(part, ignore_errors=True)
            part.mkdir(parents=True)
            subprocess.run(["cp", "-a", str(_deps() / "node_modules"), str(part)],
                           check=True, timeout=600)
            part.rename(spare)


def place_libraries(root: Path, workspace: Path, old: Path) -> None:
    """Put the libraries into `workspace`, from the copy that is being replaced
    (`old`) when there is one."""
    at = workspace / "node_modules"
    try:
        used = os.lstat(old / "node_modules")
        # Root's own folder, and not one the agent put in its place.
        if stat.S_ISDIR(used.st_mode) and used.st_uid == 0 and os.listdir(old / "node_modules"):
            (old / "node_modules").rename(at)
            return
    except OSError:
        pass
    prepare_libraries(root)
    with _spare:
        (root / "_libraries" / "node_modules").rename(at)


# ── what runs ───────────────────────────────────────────────────────────────

def anything_running() -> bool:
    return subprocess.run(["pgrep", "-U", str(UID)], capture_output=True).returncode == 0


def stop_all() -> None:
    subprocess.run(["pkill", "-KILL", "-U", str(UID)], capture_output=True, timeout=20)


def _python_env(home: str) -> dict[str, str]:
    import sparrow
    return {"PATH": "/usr/bin:/bin", "HOME": home, "TMPDIR": home, "LANG": "C.UTF-8",
            "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "SPARROW_BROWSER": "room",
            "PYTHONPATH": str(Path(sparrow.__file__).resolve().parents[1]),
            "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "0")}


def browser_job(job: str, *args: str) -> bytes:
    """Run one of `look`'s jobs as the limited user: Chromium's own sandbox does
    not work in here, so a page that broke it must not find itself root."""
    r = subprocess.run(limited_user([sys.executable, "-m", "sparrow.workshop.look", job, *args],
                                    _python_env("/tmp"), Path("/tmp")),
                       capture_output=True, timeout=170)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[-600:] or f"browser: {r.returncode}")
    return r.stdout


# ── pages from outside ──────────────────────────────────────────────────────
# Reference sites, and the design pictures a model wrote. The office asks its
# project's room to open them, so that no browser runs beside the office's keys.
# Each job is a user of its own: a page that broke the browser finds neither the
# site nor the agent, and everything it started is ended with it.

READ_S = 150                # one pass over a site
VISIT_S = 2 * READ_S + 40   # it may take a second, and starting up
# Three at once on two CPUs ran out of time with a third of the pictures taken.
_places = threading.BoundedSemaphore(2)
_visitor = itertools.count()
_visits: set[int] = set()


def visiting() -> bool:
    return bool(_visits)


def visit(root: Path, ask: dict) -> BinaryIO:
    """Run `sparrow.reader` on `ask`. What it made, as a tar: `result.json` and
    the pictures. RuntimeError when it made nothing."""
    if not name():
        raise RuntimeError("only a room opens pages from outside")
    uid = VISITORS + next(_visitor) % 1000
    _visits.add(uid)            # a room somebody waits in is not closed either
    try:
        with _places:
            return _visit(root, ask, uid)
    finally:
        _visits.discard(uid)


def _visit(root: Path, ask: dict, uid: int) -> BinaryIO:
    from sparrow.workshop import files

    work = Path(tempfile.mkdtemp(prefix="_visit-", dir=root))
    try:
        (work / "out").mkdir()
        (work / "ask.json").write_text(json.dumps({**ask, "budget": READ_S}), encoding="utf-8")
        subprocess.run(["chown", "-R", f"{uid}:{uid}", str(work)], check=True, timeout=60)
        why = f"timed out after {VISIT_S}s"
        with contextlib.suppress(subprocess.TimeoutExpired):
            r = subprocess.run(limited_user(
                [sys.executable, "-m", "sparrow.reader", json.dumps({"work": str(work)})],
                _python_env(str(work)), work, uid=uid), capture_output=True, timeout=VISIT_S)
            why = r.stderr[-300:].decode("utf-8", "replace").strip() or f"exit {r.returncode}"
        # Before anything is read, so that nothing changes while it is.
        subprocess.run(["pkill", "-KILL", "-U", str(uid)], capture_output=True, timeout=20)
        made = tempfile.TemporaryFile(dir=root)
        try:
            with tarfile.open(fileobj=made, mode="w") as tar:
                for rel in ("result.json", *sorted(f"out/{n}" for n in os.listdir(work / "out"))[:400]):
                    try:
                        with files.open_file(work, rel) as f:
                            info = tarfile.TarInfo(rel.removeprefix("out/"))
                            info.size = os.fstat(f.fileno()).st_size
                            tar.addfile(info, f)
                    except OSError:
                        if rel == "result.json":
                            raise RuntimeError(why) from None
            made.seek(0)
            return made
        except BaseException:
            made.close()
            raise
    finally:
        subprocess.run(["pkill", "-KILL", "-U", str(uid)], capture_output=True, timeout=20)
        shutil.rmtree(work, ignore_errors=True)
