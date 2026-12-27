"""Files the jail can write, read and written from outside it.

The jail keeps the agent's code in; it does not make what that code leaves
behind safe to handle. A link in the workspace points wherever the agent likes,
and the workshop, which is not jailed, used to follow it: `out` linked to
another project served that project as the preview, and `public/assets` linked
elsewhere had the workshop write there.

So every such access goes through here. A path is walked one folder at a time
from the workspace, and a link anywhere on the way is an error. Checking first
and opening afterwards would not do: code in the jail may still be running, and
can swap a file for a link in between.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from sparrow.workshop import room

# Always true on the servers. Windows has neither, runs no jail, and only ever
# gets here in tests and in the office's own link check.
_BY_FOLDER = os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW")


def _parts(rel: str) -> tuple[str, ...]:
    parts = PurePosixPath(rel).parts
    if not parts or ".." in parts or parts[0] == "/" or "\\" in rel or "\0" in rel:
        raise FileNotFoundError(f"not a path in the workspace: {rel!r}")
    return parts


def _open(root: Path, rel: str, flags: int, folders: bool = False,
          drop_link: bool = False) -> int:
    """A descriptor for `root/rel`. `root` itself must be out of the jail's
    reach, which a workspace is: the jail can fill it but not replace it.
    `folders` makes missing ones; `drop_link` removes a link in the file's place."""
    *above, name = _parts(rel)
    if not _BY_FOLDER:
        at = root
        for part in above:
            at = at / part
            if folders:
                at.mkdir(exist_ok=True)
            if at.is_symlink():
                raise NotADirectoryError(f"a link: {rel!r}")
        if (at / name).is_symlink():
            if not drop_link:
                raise FileNotFoundError(f"a link: {rel!r}")
            (at / name).unlink()
        return os.open(at / name, flags | getattr(os, "O_BINARY", 0), 0o644)

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in above:
            if folders:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                    if room.name():     # made by root, for the agent to use
                        os.chown(part, room.UID, room.UID, dir_fd=fd, follow_symlinks=False)
                except FileExistsError:
                    pass
            inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = inner
        if drop_link:
            try:
                if stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass
        # O_NONBLOCK: opening a named pipe would otherwise wait for ever.
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=fd)
    finally:
        os.close(fd)


def _regular(fd: int, mode: str, rel: str) -> BinaryIO:
    kind = os.fstat(fd).st_mode
    if not stat.S_ISREG(kind):
        os.close(fd)
        raise (IsADirectoryError if stat.S_ISDIR(kind) else FileNotFoundError)(
            f"not a file: {rel!r}")
    return os.fdopen(fd, mode)


def open_file(root: Path, rel: str) -> BinaryIO:
    """`root/rel` for reading. OSError if it is missing, or a link is involved."""
    try:
        fd = _open(root, rel, os.O_RDONLY)
    except PermissionError:
        if (root / rel).is_dir():        # what Windows says for a folder
            raise IsADirectoryError(f"not a file: {rel!r}") from None
        raise
    return _regular(fd, "rb", rel)


def open_page(root: Path, rel: str) -> tuple[BinaryIO, str]:
    """(file, its path) for `root/rel`, or for the index.html of that folder."""
    try:
        return open_file(root, rel), rel
    except IsADirectoryError:
        rel = f"{rel.rstrip('/')}/index.html"
        return open_file(root, rel), rel


# The workshop reads these whole, and code in the jail decides how long they are.
MAX_TEXT = 20_000_000


def read_text(root: Path, rel: str) -> str:
    with open_file(root, rel) as f:
        data = f.read(MAX_TEXT + 1)
    if len(data) > MAX_TEXT:
        raise OSError(f"too large to read: {rel!r}")
    return data.decode("utf-8", "replace")


def is_file(root: Path, rel: str) -> bool:
    try:
        open_file(root, rel).close()
    except OSError:
        return False
    return True


def write(root: Path, rel: str, data: bytes, new: bool = False) -> None:
    """Write `root/rel`, making its folders. FileExistsError if `new` and taken.

    An existing file is rewritten in place, not replaced: the dossier is bound
    into a running jail, and a new file would leave the old one bound there.
    """
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if new else 0)
    fd = _open(root, rel, flags, folders=True, drop_link=not new)
    with _regular(fd, "wb", rel) as f:
        if room.name():
            # Root writes here, so a second name for a file of the workshop's
            # own must not pass for a file of the site.
            if os.fstat(fd).st_nlink > 1:
                raise OSError(f"a second name of another file: {rel!r}")
            os.fchown(fd, room.UID, room.UID)
        f.truncate(0)
        f.write(data)
