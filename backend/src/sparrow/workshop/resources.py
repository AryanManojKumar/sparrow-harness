"""How much of the machine one project may use.

The jail decides what a project's code can see, and nothing in it stops that
code from taking all the memory, every process slot or the whole disk — and the
workshop is one machine for everybody, so one stuck build stopped every site.

Memory and processes: a project's jails share one cgroup, a systemd slice under
the workshop's user, and the kernel holds it to the figures below. At the memory
limit the kernel ends the process that used the most, in that project; the rest
of the machine does not notice. Measured on three real sites: a build peaks at
0.8 GB and 156 processes and threads.

The limit is on the slice and not on the scope each jail runs in, because the
code in a jail can make namespaces, mount the cgroup files and rewrite the limit
of its own cgroup (shown on WSL; a kernel mounted with `nsdelegate` refuses). It
cannot reach the one above.

Disk: there is no quota an ordinary user can set, so a thread measures every
project whose jail is running, and stops the ones that have gone past.
"""
from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from sparrow.workshop import room

MEMORY_MB = 3000
TASKS = 1000
# The largest project so far is 0.5 GB, its history and the agent's files included.
DISK_MB = 3000
# Empty files take no space and still use the disk's fixed supply of entries.
MAX_FILES = 200_000
WATCH_SECONDS = 5.0


def _runtime_dir() -> str:
    """Where the user's systemd listens. A system service is not told."""
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def _slice(pid: str) -> str:
    # A hash, because systemd reads every "-" in a slice's name as a level.
    return f"sparrow-{hashlib.sha256(pid.encode()).hexdigest()[:16]}.slice"


@lru_cache(maxsize=1024)
def _hold(pid: str, memory_mb: int, tasks: int) -> str:
    """Give the project's slice its limits, once, and name it. They stay until
    the machine restarts, whether or not anything is running."""
    name = _slice(pid)
    subprocess.run(["systemctl", "--user", "set-property", "--runtime", name,
                    f"MemoryMax={memory_mb}M", "MemorySwapMax=0", f"TasksMax={tasks}"],
                   check=True, capture_output=True, timeout=20)
    return name


def _scope(pid: str, unit: str) -> list[str]:
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect",
            f"--slice={_hold(pid, MEMORY_MB, TASKS)}", unit,
            # One process over the limit, not the whole scope: the agent
            # outlives the build it started, and reads that it was killed.
            "-p", "OOMPolicy=continue", "--",
            # If the machine itself runs out, a jail goes before the workshop.
            "choom", "-n", "700", "--", "nice", "-n", "5"]


@lru_cache(maxsize=1)
def available() -> bool:
    """Whether this machine holds a jail to its limits. Asked by starting one
    and reading what the kernel was told about the cgroup above it."""
    if sys.platform != "linux" or room.name():
        return False
    os.environ["XDG_RUNTIME_DIR"] = _runtime_dir()
    ask = 'cat "/sys/fs/cgroup$(dirname "$(cut -d: -f3 /proc/self/cgroup)")/memory.max"'
    try:
        r = subprocess.run([*_scope("probe", _unit("probe")), "sh", "-c", ask],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.stdout.strip() == str(MEMORY_MB * 1024 * 1024)


def _unit(pid: str) -> str:
    # Colons cannot be in a project id, so `sparrow:<pid>:*` is that project only.
    return f"--unit=sparrow:{pid}:{uuid.uuid4().hex[:12]}"


def limited(argv: list[str], pid: str) -> list[str]:
    """`argv`, held to the limits, for project `pid`."""
    return [*_scope(pid, _unit(pid)), *argv] if available() else argv


def limited_shell(pid: str) -> str:
    """The same as text to put before a command in a shell script. The unit's
    name must be new each time the script runs, so the shell completes it."""
    if not available():
        return ""
    words = [shlex.quote(w) for w in _scope(pid, "UNIT")]
    words[words.index("UNIT")] = f'--unit=sparrow:{pid}:"$$-$(date +%s%N)"'
    return " ".join(words) + " "


def enforce(required: bool) -> str:
    """One line for the log; raises on a server where the limits do not work."""
    if room.name():
        return f"the container's own, {room.MAX_PROCESSES} processes and {DISK_MB} MB of disk"
    if available():
        return (f"each project held to {MEMORY_MB} MB of memory, {TASKS} processes "
                f"and {DISK_MB} MB of disk")
    if required:
        raise RuntimeError(
            "refusing to start: jails cannot be held to a memory limit, so one site could stop "
            "the machine. The workshop's user needs its own systemd: "
            "`loginctl enable-linger <user>` (deploy/setup-workshop.sh does it)")
    return "OFF (no systemd for this user): one site can use all the machine's memory"


# ── disk ────────────────────────────────────────────────────────────────────

def sizes(folder: Path):
    """(bytes on disk, 1) for everything below `folder`. Links are not followed."""
    stack = [folder]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                        # `st_blocks`: a sparse file claims more than it takes.
                        yield getattr(st, "st_blocks", (st.st_size + 511) // 512) * 512, 1
                        if e.is_dir(follow_symlinks=False):
                            stack.append(Path(e.path))
                    except OSError:
                        continue            # deleted since it was listed
        except OSError:
            continue


def over_disk(folders: list[Path]) -> bool:
    """Past the limit? Stops counting as soon as it knows."""
    size = files = 0
    for folder in folders:
        for n, one in sizes(folder):
            size += n
            files += one
            if size > DISK_MB * 1_000_000 or files > MAX_FILES:
                return True
    return False


def running() -> set[str]:
    """The projects with a jail alive now, from the kernel's own list."""
    if room.name():
        return {room.name()} if room.anything_running() else set()
    uid = os.getuid()
    at = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/sparrow.slice")
    return {p.name.split(":")[1] for p in at.glob("*.slice/sparrow:*:*.scope")}


def stop(pid: str) -> None:
    """End everything running in the project's jails."""
    if room.name():
        return room.stop_all()
    subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"sparrow:{pid}:*.scope"],
                   capture_output=True, timeout=20)


def watch(folders: Callable[[str], list[Path]], on_full: Callable[[str], None]) -> None:
    """Call `on_full` for any running project past its disk limit, for ever. It
    must `stop` the project."""
    def loop() -> None:
        while True:
            time.sleep(WATCH_SECONDS)
            for pid in running():
                try:
                    if over_disk(folders(pid)):
                        print(f"workshop: {pid} went past its disk limit; stopping it",
                              flush=True)
                        on_full(pid)
                except Exception as e:  # noqa: BLE001 — one project must not end the watch
                    print(f"workshop: could not check the disk use of {pid}: {e}", flush=True)

    if available() or room.name():
        threading.Thread(target=loop, name="disk-watch", daemon=True).start()
