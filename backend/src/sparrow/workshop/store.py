"""Projects on the workshop's disk: import, export, checkpoints.

    <root>/<pid>/workspace/        the website (what the jail sees read-write)
    <root>/<pid>/dsh-home/         the agent's sessions
    <root>/<pid>/checkpoints.git/  history of the workspace
    <root>/<pid>/launcher.sh       the jailed `dsh` the SDK execs

Checkpoints are git, with the git directory OUTSIDE the workspace. Inside it,
the agent could rewrite or delete its own history with one bash call, and undo
is the user's safety net against exactly the turns that went wrong. Outside,
the jail cannot see it at all. git itself runs in a jail of its own
(`jail.git_jail_argv`), because the files it saves can tell it to run a program.

A project id becomes a path, so it is validated before it touches the disk.
Uploaded archives are extracted with tarfile's `data` filter, which refuses
absolute paths, `..`, links leaving the destination and device files — the
office is trusted, but an archive is still bytes that name paths.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
from html.parser import HTMLParser
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from sparrow.workshop import files, resources, room
from sparrow.workshop.jail import git_jail_argv

_PID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

# Never shipped in either direction. node_modules is mounted from the shared
# install; .next and out are build products the workshop makes itself.
EXCLUDE = ("node_modules", ".next", "out")

MAX_ARCHIVE = 200_000_000
# Before compression: an archive is held in memory here and by the office, and
# gigabytes of zeros pack into almost nothing.
MAX_UNPACKED = 600_000_000
GIT_TIMEOUT = 120


class StoreError(ValueError):
    pass


def valid_pid(pid: str) -> str:
    if not _PID.match(pid):
        raise StoreError(f"invalid project id {pid!r}")
    return pid


@dataclass(frozen=True)
class Project:
    pid: str
    dir: Path

    @property
    def workspace(self) -> Path:
        return self.dir / "workspace"

    @property
    def home(self) -> Path:
        return self.dir / "dsh-home"

    @property
    def git_dir(self) -> Path:
        return self.dir / "checkpoints.git"

    @property
    def exclude(self) -> Path:
        """What the history leaves out. Beside the git directory, not in it:
        whatever git was made to run could have put a link there."""
        return self.dir / "checkpoints.exclude"

    @property
    def launcher(self) -> Path:
        return self.dir / "launcher.sh"

    @property
    def turns(self) -> Path:
        """One JSON line per studio turn: what was asked, what came of it."""
        return self.dir / "turns.jsonl"

    @property
    def dossier(self) -> Path:
        return self.workspace / "AGENTS.md"

    @property
    def export(self) -> Path:
        return self.workspace / "out"

    def exists(self) -> bool:
        return self.workspace.is_dir() and self.git_dir.is_dir()


def project(root: Path, pid: str) -> Project:
    return Project(valid_pid(pid), root / pid)


def _excluded(name: str) -> bool:
    parts = [p for p in PurePosixPath(name).parts if p != "."]
    return bool(parts) and (parts[0] in EXCLUDE or parts[0] == ".git")


def routes(export: Path) -> list[str]:
    """The pages of a built export, as URL paths: ["/", "/pricing/", …].

    Next's own error pages are not pages an owner made.
    """
    if export.is_symlink() or not export.is_dir():
        return []
    out = []
    for html in export.rglob("index.html"):
        rel = html.parent.relative_to(export).as_posix()
        if rel.startswith(("_next", "_not-found", "404", "assets")):
            continue
        out.append("/" if rel == "." else f"/{rel}/")
    return sorted(out, key=lambda r: (r != "/", r))


_ASSET = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}\.(png|jpg|jpeg|webp|gif|mp4|webm)$")
MAX_ASSET = 80_000_000


def save_asset(proj: Project, name: str, data: bytes, replace: bool = False) -> str:
    """Write a generated file into public/assets/. Returns its workspace path.

    The name is a whole filename checked against a strict pattern — it comes
    from the agent through the gateway, and it is about to become a path.
    An existing file is never overwritten: the agent may be wrong about which
    image it is replacing, and the owner's own photos live in this folder too.
    `replace` is the office swapping a placeholder for the real image; the
    gateway never passes it.
    """
    if not _ASSET.match(name):
        raise StoreError(f"invalid asset name {name!r}")
    if not data or len(data) > MAX_ASSET:
        raise StoreError("asset empty or too large")
    stem, ext = name.rsplit(".", 1)
    rel, n = f"public/assets/{name}", 2
    while True:
        try:
            files.write(proj.workspace, rel, data, new=not replace)
            break
        except FileExistsError:
            rel, n = f"public/assets/{stem}-{n}.{ext}", n + 1
        except OSError as e:
            raise StoreError(f"cannot save {rel}: {e.strerror or e}") from e
    # Into the built export too, when there is one. Generation finishes in the
    # background (gateway.generate_asset), so the real file often lands AFTER
    # the build that copied its placeholder into out/ — and the preview serves
    # out/. Mirroring it there puts the real image on the live preview without
    # a rebuild; the next build copies it again from public/ anyway.
    if proj.export.is_dir():
        try:
            files.write(proj.workspace, f"out/{rel.removeprefix('public/')}", data)
        except OSError:
            pass          # the asset is saved; the next build puts it on the page
    return rel


class _Links(HTMLParser):
    """Anchors (href + visible text) and element ids from one exported page."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.ids: set[str] = set()
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.add(a["id"])
        if tag == "a":
            self._href, self._text = a.get("href") or "", []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None


def broken_links(export: Path, base: str) -> list[dict]:
    """Links on the built site that go nowhere: [{text, href, page, problem}].

    Three ways a generated link is dead, all seen on real builds: a `#`
    placeholder, a page that was never made, and an in-page anchor whose
    target never got the `id` (the generator's sections carry none). External,
    mail and phone links are not checked.
    """
    pages = routes(export)
    parsed: dict[str, _Links] = {}
    for route in pages:
        p = _Links()
        try:
            p.feed(files.read_text(export.parent, f"{export.name}{route}index.html"))
        except OSError:
            continue
        parsed[route] = p
    base = base.rstrip("/")
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for route, p in parsed.items():
        for href, text in p.links:
            if href.startswith(("http://", "https://", "mailto:", "tel:", "//")):
                continue
            problem = ""
            if href in ("", "#"):
                problem = "goes nowhere"
            else:
                path, _, anchor = href.partition("#")
                if path.startswith(base):
                    path = path[len(base):]
                target = route if not path else ("/" + path.strip("/") + "/").replace("//", "/")
                if target not in parsed:
                    problem = f"page {target} does not exist"
                elif anchor and anchor not in parsed[target].ids:
                    problem = f"nothing on {target} has id \"{anchor}\""
            key = (text, href)
            if problem and key not in seen:
                seen.add(key)
                out.append({"text": text or "(no text)", "href": href, "page": route,
                            "problem": problem})
    return out


def pack(workspace: Path) -> bytes:
    """A gzipped tar of the workspace without dependencies or build output."""
    buf = io.BytesIO()
    total = 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for folder, dirs, names in os.walk(workspace):
            at = Path(folder).relative_to(workspace)
            if at == Path("."):
                dirs[:] = [d for d in dirs if d not in EXCLUDE and d != ".git"]
                names = [n for n in names if n not in EXCLUDE and n != ".git"]
            for name in sorted(dirs) + sorted(names):
                rel = (at / name).as_posix()
                try:
                    info = tar.gettarinfo(str(workspace / rel), arcname=rel)
                    if info is None:                    # a socket
                        continue
                    if info.issym() or info.isdir():    # a link goes in as a link
                        tar.addfile(info)
                    else:
                        with files.open_file(workspace, rel) as f:
                            info = tar.gettarinfo(arcname=rel, fileobj=f)
                            total += info.size
                            if total > MAX_UNPACKED:
                                raise StoreError("the site's files are too large to send "
                                                 f"(over {MAX_UNPACKED // 1_000_000} MB)")
                            tar.addfile(info, f)
                except FileNotFoundError:
                    continue      # deleted, or swapped for a link, since it was listed
    return buf.getvalue()


IMPORTED = "Imported the generated site"


def import_workspace(proj: Project, archive: bytes) -> None:
    """Replace the project's workspace with the archive, then checkpoint it."""
    if len(archive) > MAX_ARCHIVE:
        raise StoreError("archive too large")
    proj.dir.mkdir(parents=True, exist_ok=True)
    staging = proj.dir / "workspace.incoming"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            members = [m for m in tar.getmembers() if not _excluded(m.name)]
            tar.extractall(staging, members=members, filter="data")
    except (tarfile.TarError, OSError) as e:
        shutil.rmtree(staging, ignore_errors=True)
        raise StoreError(f"bad archive: {e}") from e
    _settle_in(proj, staging)
    # A new workspace is a new build, and the agent's conversation was about the
    # old one. Measured on the voiceowl resume of 2026-12-10: the resumed agent
    # read its own "the workspace is unavailable" turns, answered "the workspace
    # is available again, I'll build now" and ended the turn having built
    # nothing. The last conversation is kept beside it for debugging.
    sessions = proj.home / "sessions"
    if sessions.is_dir():
        prev = proj.home / "sessions.prev"
        shutil.rmtree(prev, ignore_errors=True)
        sessions.rename(prev)
    if proj.turns.is_file():              # the turns' notes were about it too
        proj.turns.replace(proj.dir / "turns.prev.jsonl")
    _write_exclude(proj)
    if not proj.git_dir.is_dir():
        proj.git_dir.mkdir()         # the jail binds it, so it has to be there
        room.lock_history(proj.git_dir)
        try:
            _git(proj, "init", "-q")
        except StoreError:
            shutil.rmtree(proj.git_dir, ignore_errors=True)
            raise
    checkpoint(proj, IMPORTED)


def _settle_in(proj: Project, staging: Path) -> None:
    """Make `staging` the project's workspace, with what a build needs in place."""
    if room.name():
        room.give(staging)
        room.place_libraries(proj.dir.parent, staging, proj.workspace)
    shutil.rmtree(proj.workspace, ignore_errors=True)
    staging.rename(proj.workspace)
    # The mount point for the shared node_modules. Empty on disk; the jail
    # binds the real one over it.
    (proj.workspace / "node_modules").mkdir(exist_ok=True)
    proj.home.mkdir(exist_ok=True)
    room.give(proj.home)


# ── the whole project in one file ───────────────────────────────────────────
# What outlives a room: the site, its built export, its history and the notes of
# earlier turns. Not the agent's own files, which it makes again.

SAVED = ("checkpoints.git", "checkpoints.exclude", "turns.jsonl")
_NOT_SAVED = ("node_modules", ".next", ".git")
MAX_SAVED = 1_500_000_000


def save_to(proj: Project, out: BinaryIO) -> None:
    """Write the project to `out` as a gzipped tar."""
    total = 0
    # Level 1: most of it is pictures, which do not get smaller.
    with tarfile.open(fileobj=out, mode="w:gz", compresslevel=1) as tar:
        for top in ("workspace", *SAVED):
            base = proj.dir / top
            if base.is_symlink() or not base.exists():
                continue
            if base.is_file():
                tar.add(base, arcname=top, recursive=False)
                continue
            for folder, dirs, names in os.walk(base):
                at = Path(folder).relative_to(proj.dir)
                if top == "workspace" and at == Path(top):
                    dirs[:] = [d for d in dirs if d not in _NOT_SAVED]
                    names = [n for n in names if n not in _NOT_SAVED]
                for name in sorted(dirs) + sorted(names):
                    rel = (at / name).as_posix()
                    try:
                        info = tar.gettarinfo(str(proj.dir / rel), arcname=rel)
                        if info is None:
                            continue
                        if info.issym() or info.isdir():
                            tar.addfile(info)
                            continue
                        with files.open_file(proj.dir, rel) as f:
                            info = tar.gettarinfo(arcname=rel, fileobj=f)
                            total += info.size
                            if total > MAX_SAVED:
                                raise StoreError("the project is too large to save")
                            # Two names for one file would become a link in the tar.
                            info.type, info.linkname = tarfile.REGTYPE, ""
                            tar.addfile(info, f)
                    except FileNotFoundError:
                        continue


def _saved_member(m: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    top, _, rest = m.name.partition("/")
    if top not in ("workspace", *SAVED) or rest.split("/")[0] in _NOT_SAVED and top == "workspace":
        return None
    if m.issym() and top != "workspace":
        return None
    try:
        return tarfile.data_filter(m, dest)
    except tarfile.LinkOutsideDestinationError:
        return None                 # the agent's own link; nothing of the site
    except tarfile.AbsoluteLinkError:
        return None


def bring_back(proj: Project, saved: BinaryIO) -> None:
    """Put a saved project back, in place of whatever is there."""
    staging = proj.dir.parent / f"{proj.pid}.incoming"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=saved, mode="r:gz") as tar:
            total = 0
            for m in tar:
                total += m.size
                if total > MAX_SAVED:
                    raise StoreError("the project is too large")
                tar.extract(m, staging, filter=_saved_member)
        if not (staging / "workspace").is_dir() or not (staging / "checkpoints.git").is_dir():
            raise StoreError("not a saved project")
        proj.dir.mkdir(parents=True, exist_ok=True)
        _settle_in(proj, staging / "workspace")
        for name in SAVED:
            old, new = proj.dir / name, staging / name
            if old.is_dir():
                shutil.rmtree(old)
            else:
                old.unlink(missing_ok=True)
            if new.exists():
                new.rename(old)
        unlock(proj)                    # it may have been saved with one
        room.lock_history(proj.git_dir)
    except (tarfile.TarError, OSError, EOFError) as e:
        raise StoreError(f"bad archive: {e}") from e
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def since_import(proj: Project, limit: int = 5) -> list[str]:
    """Checkpoint titles after the latest import, oldest first."""
    rows: list[str] = []
    for c in checkpoints(proj, limit=50):
        if c["message"] == IMPORTED:
            break
        rows.append(c["message"])
    return list(reversed(rows[:limit]))


def _write_exclude(proj: Project) -> None:
    # AGENTS.md is the office's to write, not part of the site: undoing a turn
    # must not roll back what the agent is told about the site.
    proj.exclude.write_text("".join(f"/{x}\n" for x in (*EXCLUDE, "AGENTS.md", "refs")))


def write_dossier(proj: Project, text: str) -> None:
    """Put the office's dossier at the workspace root, plus the studio's history.

    The history is the workshop's own knowledge — what was changed here and
    when — so it is appended here rather than sent by the office.
    """
    _write_exclude(proj)
    rows = [c for c in checkpoints(proj) if c["message"] != IMPORTED]
    if rows:
        text += ("\n## Changes already made in the studio (newest first)\n\n"
                 + "\n".join(f"- {c['message']}" for c in rows[:30]) + "\n")
    try:
        files.write(proj.workspace, proj.dossier.name, text.encode())
    except OSError as e:
        raise StoreError(f"cannot write {proj.dossier.name}: {e.strerror or e}") from e


# ── checkpoints ─────────────────────────────────────────────────────────────

def _run_git(proj: Project, *args: str) -> subprocess.CompletedProcess:
    argv = [f"--git-dir={proj.git_dir}", f"--work-tree={proj.workspace}",
            "-c", "user.name=workshop", "-c", "user.email=workshop@localhost",
            "-c", "commit.gpgsign=false", "-c", f"core.excludesFile={proj.exclude}", *args]
    # The workshop is Linux only. Anywhere else this is a test, on its own files;
    # on Linux there is no way round the jail, missing bwrap included.
    argv = (resources.limited(git_jail_argv(proj.workspace, proj.git_dir, proj.exclude, argv),
                              proj.pid)
            if sys.platform == "linux" else ["git", *argv])
    try:
        return subprocess.run(argv, capture_output=True, text=True, errors="replace",
                              timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise StoreError(f"git {args[0]}: timed out") from None


def _git(proj: Project, *args: str) -> str:
    r = _run_git(proj, *args)
    if r.returncode != 0:
        raise StoreError(f"git {args[0]}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def changed_files(proj: Project) -> list[str]:
    """Paths that differ from the last checkpoint, including new files."""
    _git(proj, "add", "-A")
    out = _git(proj, "diff", "--cached", "--name-only")
    return [line for line in out.splitlines() if line]


def files_since(proj: Project, base: str) -> list[str]:
    """Paths that differ between checkpoint `base` and the working tree."""
    _git(proj, "add", "-A")
    out = _git(proj, "diff", "--cached", "--name-only", base)
    return [line for line in out.splitlines() if line]


def checkpoint(proj: Project, message: str) -> str | None:
    """Commit the workspace if anything changed. Returns the new id, or None."""
    _git(proj, "add", "-A")
    has_head = _run_git(proj, "rev-parse", "--verify", "-q", "HEAD").returncode == 0
    if has_head and not _git(proj, "diff", "--cached", "--name-only").strip():
        return None
    _git(proj, "commit", "-q", "-m", message[:200])
    return _git(proj, "rev-parse", "--short", "HEAD").strip()


def checkpoints(proj: Project, limit: int = 50) -> list[dict]:
    out = _git(proj, "log", f"-{limit}", "--format=%h%x09%ct%x09%s")
    rows = []
    for line in out.splitlines():
        cid, ts, msg = line.split("\t", 2)
        rows.append({"id": cid, "at": int(ts), "message": msg})
    return rows


def restore(proj: Project, cid: str, message: str) -> str | None:
    """Make the workspace match checkpoint `cid`, recorded as a NEW checkpoint.

    Forward-only: undo is itself undoable, and nothing the user saw is lost.
    """
    if not re.fullmatch(r"[0-9a-f]{4,40}", cid):
        raise StoreError(f"invalid checkpoint id {cid!r}")
    _git(proj, "rev-parse", "--verify", "-q", f"{cid}^{{commit}}")
    # Drop anything untracked first so files the turn created disappear too.
    _git(proj, "clean", "-fdq")
    _git(proj, "read-tree", "-u", "--reset", cid)
    return checkpoint(proj, message)


def head(proj: Project) -> str:
    return _git(proj, "rev-parse", "HEAD").strip()


def unlock(proj: Project) -> None:
    """Remove the lock of a git that was killed: with it there, every later
    change to the site is refused. Only while nothing else works on the project."""
    for name in ("index.lock", "HEAD.lock"):
        (proj.git_dir / name).unlink(missing_ok=True)


def reset_to(proj: Project, cid: str) -> None:
    """Make the workspace match `cid` WITHOUT recording anything.

    For throwing away a turn that never became a checkpoint: a change that
    broke the build was never shown to the user, so there is nothing to undo.
    """
    unlock(proj)
    _git(proj, "clean", "-fdq")
    _git(proj, "read-tree", "-u", "--reset", cid)


# What the agent and its builds leave outside the history; each is made again
# when it is next needed.
_REMADE = (".next", "out")


def sweep(proj: Project) -> None:
    """After a project went past its disk limit: remove what takes the space and
    `reset_to` leaves alone. Nothing of the site itself."""
    limit = resources.DISK_MB * 1_000_000 // 4
    for folder in (*(proj.workspace / d for d in _REMADE), proj.home):
        if sum(n for n, _ in resources.sizes(folder)) > limit:
            shutil.rmtree(folder, ignore_errors=True)
    proj.home.mkdir(exist_ok=True)
    _run_git(proj, "prune", "--expire=now")     # files saved for a turn that was thrown away


def squash_since(proj: Project, base: str, message: str) -> str | None:
    """Fold everything after `base`, plus the working tree, into one checkpoint.

    A turn makes intermediate commits while it builds and fixes; the user asked
    for one thing and gets one step in the history, undoable as one.
    """
    _git(proj, "reset", "-q", "--soft", base)
    return checkpoint(proj, message)


def drop_since(proj: Project, base: str) -> None:
    """Forget every checkpoint after `base` and put its files back."""
    _git(proj, "reset", "-q", "--soft", base)
    reset_to(proj, base)


def undo(proj: Project) -> str | None:
    """Restore the checkpoint before the latest one."""
    rows = checkpoints(proj, limit=2)
    if len(rows) < 2:
        raise StoreError("nothing to undo")
    return restore(proj, rows[1]["id"], f"Undid: {rows[0]['message']}")
