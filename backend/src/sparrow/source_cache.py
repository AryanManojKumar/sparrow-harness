"""Reference sites read once, reused across projects.

Reading a site is the browser half of SOURCES: measured on voiceowl-ai, three
sites took 95 s before the first model call, and the same three are read again
for every project that names them. A site's own page does not change between
two projects started an afternoon apart, so a read is kept per URL for a week.

What is kept is exactly what `scout.extract` returned — the measured bands,
register and palette — plus every capture file it wrote. Paths inside the
result point at the project that first read the site, so they are stored with
a placeholder for the folder and rewritten into the new project on the way out.
Only complete reads are kept: a wall, a timeout or a thin page is read again.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import os
import pickle
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "cache" / "sources"
TTL = float(os.environ.get("SPARROW_SOURCE_CACHE_DAYS", "7")) * 86400
_OUT = "\x00OUT\x00"


def enabled() -> bool:
    return os.environ.get("SPARROW_SOURCE_CACHE", "1") != "0"


def _key(url: str) -> str:
    u = url.strip().lower().rstrip("/")
    return hashlib.sha256(u.encode()).hexdigest()[:24]


def _rewrite(obj, old: str, new: str, files: set[str] | None = None):
    """Return obj with every string beginning with `old` re-rooted at `new`."""
    if isinstance(obj, str):
        if obj.startswith(old):
            if files is not None:
                files.add(obj[len(old):].lstrip("/"))
            return new + obj[len(old):]
        return obj
    if isinstance(obj, Path):
        return Path(_rewrite(str(obj), old, new, files))
    if isinstance(obj, list):
        return [_rewrite(x, old, new, files) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_rewrite(x, old, new, files) for x in obj)
    if isinstance(obj, dict):
        return {k: _rewrite(v, old, new, files) for k, v in obj.items()}
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        # Every attribute, not only declared fields: the sources stage hangs
        # `_bands` on a Register after the fact.
        clone = copy.copy(obj)
        for k, v in vars(obj).items():
            setattr(clone, k, _rewrite(v, old, new, files))
        return clone
    return obj


def load(url: str, out_dir: Path):
    """The cached read of `url`, re-rooted in `out_dir`, or None."""
    if not enabled():
        return None
    d = ROOT / _key(url)
    meta = d / "extract.pkl"
    if not meta.is_file() or time.time() - meta.stat().st_mtime > TTL:
        return None
    try:
        stored = pickle.loads(meta.read_bytes())
    except Exception:  # noqa: BLE001 — a stale format is a miss, not a failure
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    for f in (d / "files").rglob("*"):
        if f.is_file():
            dest = out_dir / f.relative_to(d / "files")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
    return _rewrite(stored, _OUT, str(out_dir))


def save(url: str, out_dir: Path, result) -> None:
    """Keep a complete read. Never raises: the cache is never why a run fails."""
    if not enabled() or not getattr(result, "ok", False) or len(result.bands) < 4:
        return
    try:
        files: set[str] = set()
        stored = _rewrite(result, str(out_dir), _OUT, files)
        d = ROOT / _key(url)
        tmp = d.with_suffix(".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        (tmp / "files").mkdir(parents=True)
        for rel in files:
            src = out_dir / rel
            if src.is_file():
                dest = tmp / "files" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
        (tmp / "extract.pkl").write_bytes(pickle.dumps(stored))
        (tmp / "url.txt").write_text(url)
        shutil.rmtree(d, ignore_errors=True)
        tmp.rename(d)
    except Exception:  # noqa: BLE001
        pass
