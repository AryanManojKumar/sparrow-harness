"""Take answers and files of real size from one finished project.

    uv run python ../deploy/load/material.py <project folder> <its built workspace> <saved read .pkl> <out>
"""
from __future__ import annotations

import base64
import copy
import io
import json
import pickle
import shutil
import sys
import tarfile
from pathlib import Path

from PIL import Image
from pydantic import TypeAdapter

from sparrow.scout import SiteExtract
from sparrow.workshop.store import pack


def tar(path: Path, mode: str, files: dict[str, bytes]) -> None:
    with tarfile.open(path, mode) as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))


def main(project: Path, built: Path, read: Path, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    shots = sorted((project / "sources").glob("*-b*.png"))
    found = pickle.loads(read.read_bytes())         # written by this program, on this machine
    found.bands = [copy.copy(b) for b in (found.bands * 3)[:9]]
    pictures = {}
    for i, b in enumerate(found.bands):
        b.index = i
        b.shot = Path(f"\x00OUT\x00/b{i:02d}.png")
        pictures[f"b{i:02d}.png"] = shots[i % len(shots)].read_bytes()
    if found.register is not None:
        found.register.videos, found.register.canvases = [], []
    raw = TypeAdapter(SiteExtract).dump_json(found)
    tar(out / "visit.tar", "w", {"result.json": raw.replace(b"\\\\b", b"/b"), **pictures})
    drawn = sorted((project / "specimens").glob("*.png"))[0].read_bytes()
    tar(out / "drawn.tar", "w", {"result.json": b"{}", "direction-0.png": drawn, "sources.png": drawn})

    (out / "workspace.tgz").write_bytes(pack(built))
    with tarfile.open(out / "saved.tgz", "w:gz") as t:
        t.add(built, "workspace", filter=lambda m: None if "node_modules" in m.name or "/.next" in m.name else m)
    shutil.copyfile(built / "out" / "index.html", out / "index.html")
    still = Image.open(project / "shots" / "studio-thumb.jpg").convert("RGB")
    still.save(out / "still.jpg")
    # What the picture maker sends: 1536 x 1024, about as heavy as a photograph.
    import os
    grain = Image.frombytes("RGB", (512, 341), os.urandom(512 * 341 * 3)).resize((1536, 1024), Image.BICUBIC)
    Image.blend(still.resize((1536, 1024)), grain, 0.12).save(out / "picture.png")
    page = io.BytesIO()
    still.resize((1440, 5000)).save(page, "PNG")
    direction = json.loads((project / "directions.json").read_text(encoding="utf-8"))[0]
    (out / "answers.json").write_text(json.dumps({
        "design": {**direction["design_system"], "revised": direction.get("revised", "")},
        "reading": json.loads((project / "reading.json").read_text(encoding="utf-8")),
        "shot": base64.b64encode(page.getvalue()).decode()}))
    for f in sorted(out.iterdir()):
        print(f"{f.stat().st_size / 1e6:8.2f} MB  {f.name}")


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
