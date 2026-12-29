"""The office's side of the workshop contract.

Plain httpx against the workshop's HTTP API — the office never imports the
agent SDK and never touches a workspace the workshop holds. Configured by
WORKSHOP_URL and WORKSHOP_TOKEN in the office's environment.

With SPARROW_ROOMS every project has a workshop of its own (`sparrow.rooms`):
the same calls then go to that project's room, which opens when it is needed.
What only reads a finished site is answered from the office's own copy.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import time
from pathlib import Path
from typing import BinaryIO, Iterator
from urllib.parse import quote

import httpx

from sparrow.workshop.store import StoreError, pack


VISIT_MAX = 400_000_000
# A turn's stream says something every 15 s (`app.BEAT`). Longer than this
# without a word means the connection is dead, whatever the socket says.
SILENCE = 60.0
COME_BACK = 8           # tries in a row, about a minute and a half
_PLAIN = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,200}")


class WorkshopError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"workshop {status}: {detail}")
        self.status = status
        self.detail = detail


def _inside(value: str) -> str:
    """`value` as part of an address below one project, and never above it.

    httpx resolves `..` before it sends, with the office's token on the request:
    a preview path of `../../other/workspace` downloaded another owner's site,
    and a checkpoint id of `../../other/undo` undid it.
    """
    if "\\" in value or any(part in (".", "..") for part in value.split("/")):
        raise WorkshopError(404, "no such address in this project")
    return quote(value)


class Workshop:
    def __init__(self, url: str | None = None, token: str | None = None) -> None:
        self._rooms = None
        if url is None and token is None:
            from sparrow import rooms
            if rooms.on():
                self._rooms, self.url = rooms, "rooms"
                return
        self.url = (url or os.environ.get("WORKSHOP_URL") or "http://127.0.0.1:8100").rstrip("/")
        token = token or os.environ.get("WORKSHOP_TOKEN")
        if not token:
            raise WorkshopError(503, "WORKSHOP_TOKEN is not set in the office environment")
        self._headers = {"authorization": f"Bearer {token}"}

    def _client(self, pid: str, timeout: float = 60) -> httpx.Client:
        if self._rooms:
            _inside(pid)
            try:
                room = self._rooms.enter(pid)
            except self._rooms.RoomError as e:
                raise WorkshopError(503, str(e)) from e
            return httpx.Client(base_url=room.url, timeout=httpx.Timeout(timeout, connect=10),
                                headers={"authorization": f"Bearer {room.token}"})
        return httpx.Client(base_url=self.url, headers=self._headers,
                            timeout=httpx.Timeout(timeout, connect=10))

    def _empty(self, pid: str) -> bool:
        """Rooms, and none is open yet for this project: its saved copy is the site."""
        if self._rooms is None:
            return False
        try:
            room = self._rooms.current(pid)
            return room is None or not room.url
        except StoreError as e:
            raise WorkshopError(404, str(e)) from e

    @contextlib.contextmanager
    def _changing(self, pid: str, keep: bool = True) -> Iterator[None]:
        """Around anything that changes the site: a room's disk goes when it does,
        so the project is fetched and kept straight after (`keep`), or soon."""
        self._empty(pid)            # refuses what is not a project id
        if self._rooms:
            self._rooms.changed(pid)
        try:
            yield
        finally:
            if self._rooms:
                self._rooms.changed(pid)
                if keep:
                    self._rooms.save(pid)

    @staticmethod
    def _check(r: httpx.Response) -> httpx.Response:
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise WorkshopError(r.status_code, str(detail))
        return r

    def info(self, pid: str) -> dict:
        if self._empty(pid):
            return {"exists": self._rooms.saved(pid), "busy": False,
                    "has_preview": bool(self._rooms.kept_pages(pid))}
        with self._client(pid) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}")).json()

    def push(self, pid: str, workspace: Path) -> dict:
        with self._changing(pid), self._client(pid, 300) as c:
            return self._check(c.put(f"/projects/{_inside(pid)}/workspace", content=pack(workspace),
                                     headers={"content-type": "application/gzip"})).json()

    def ensure(self, pid: str, workspace: Path) -> bool:
        """Hand the project to the workshop if it does not hold it yet.

        Once handed over the workshop's copy is the one that changes; pushing
        again would overwrite the user's studio edits with the generated site.
        Returns True if this call did the handover.
        """
        if self.info(pid)["exists"]:
            return False
        self.push(pid, workspace)
        return True

    def put_dossier(self, pid: str, text: str) -> dict:
        with self._client(pid) as c:
            return self._check(c.put(f"/projects/{_inside(pid)}/dossier", content=text.encode(),
                                     headers={"content-type": "text/markdown"})).json()

    def preview(self, pid: str, path: str, range_: str | None = None) -> httpx.Response:
        """One file of the built export, as the workshop serves it (status kept).

        `range_` is the browser's Range header, passed through. A <video> reads
        an MP4 in pieces — often its index at the END of the file first — and
        the workshop's FileResponse answers 206 with just that piece. Dropping
        the header made every request a full 200 from byte 0, which Chrome
        rejects ("FFmpegDemuxer: data source error"): generated videos never
        played in the preview, and every one re-sent the whole file.
        """
        if self._empty(pid):
            _inside(path)
            return self._rooms.kept_file(pid, path, range_)
        with self._client(pid) as c:
            return c.get(f"/projects/{_inside(pid)}/preview/{_inside(path)}",
                         headers={"Range": range_} if range_ else None)

    def visit(self, pid: str, ask: dict, dest: Path) -> None:
        """Have the project's room open a page from outside (`room.visit`), and
        put what it made in `dest`. A room is not trusted: files only, by a plain
        name, and no more than `VISIT_MAX` of them together."""
        with self._client(pid, 800) as c, tempfile.TemporaryFile() as f:
            with c.stream("POST", f"/projects/{_inside(pid)}/visit", json=ask) as r:
                if r.status_code >= 400:
                    r.read()
                    self._check(r)
                for piece in r.iter_bytes(1 << 20):
                    if f.tell() + len(piece) > VISIT_MAX:
                        raise WorkshopError(502, "the pictures of this page are too large")
                    f.write(piece)
            f.seek(0)
            try:
                with tarfile.open(fileobj=f, mode="r:") as tar:
                    for m in tar:
                        if m.isreg() and _PLAIN.fullmatch(m.name):
                            with (dest / m.name).open("wb") as out:
                                shutil.copyfileobj(tar.extractfile(m), out)
            except (tarfile.TarError, OSError) as e:
                raise WorkshopError(502, f"the room answered with something else: {e}") from e

    def pull(self, pid: str, into: BinaryIO) -> None:
        """The site as a gzipped tar, written to `into`."""
        with self._client(pid, 300) as c:
            with c.stream("GET", f"/projects/{_inside(pid)}/workspace") as r:
                if r.status_code >= 400:
                    r.read()
                    self._check(r)
                for piece in r.iter_bytes(1 << 20):
                    into.write(piece)

    def build(self, pid: str) -> dict:
        with self._changing(pid), self._client(pid, 400) as c:
            return self._check(c.post(f"/projects/{_inside(pid)}/build")).json()

    def put_asset(self, pid: str, name: str, data: bytes, replace: bool = False) -> dict:
        with self._changing(pid, keep=False), self._client(pid, 120) as c:
            return self._check(c.put(f"/projects/{_inside(pid)}/assets/{_inside(name)}", content=data,
                                     params={"replace": "true"} if replace else None,
                                     headers={"content-type": "application/octet-stream"})).json()

    def pages(self, pid: str) -> list[str]:
        if self._empty(pid):
            return self._rooms.kept_pages(pid)
        with self._client(pid) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/pages")).json()

    def links(self, pid: str) -> list[dict]:
        if self._empty(pid):
            return self._rooms.kept_links(pid)
        with self._client(pid) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/links")).json()

    def shots(self, pid: str, route: str = "/") -> list[dict]:
        with self._client(pid, 120) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/shots", params={"route": route})).json()

    def still(self, pid: str) -> bytes:
        if self._empty(pid):            # a picture for a card is not worth a room
            picture = self._rooms.kept_still(pid)
            if picture is None:
                raise WorkshopError(404, "no picture of this site was kept")
            return picture
        with self._client(pid, 120) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/still")).content

    def measure(self, pid: str, route: str = "/") -> dict:
        with self._client(pid, 180) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/measure",
                                     params={"route": route})).json()

    def cancel(self, pid: str) -> bool:
        """Stop the project's running turn; True if one was running."""
        if self._empty(pid):
            return False
        with self._client(pid) as c:
            return bool(self._check(c.post(f"/projects/{_inside(pid)}/cancel")).json().get("stopped"))

    def checkpoints(self, pid: str) -> list[dict]:
        if self._empty(pid):
            return self._rooms.about(pid).get("checkpoints", [])
        with self._client(pid) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/checkpoints")).json()

    def undo(self, pid: str) -> dict:
        with self._changing(pid), self._client(pid, 400) as c:     # it builds the site
            return self._check(c.post(f"/projects/{_inside(pid)}/undo")).json()

    def restore(self, pid: str, cid: str) -> dict:
        with self._changing(pid), self._client(pid, 400) as c:
            return self._check(c.post(f"/projects/{_inside(pid)}/restore/{_inside(cid)}")).json()

    def turn(self, pid: str, message: str, llm_token: str,
             look: bool = True, fresh: bool = False,
             look_only: bool = False) -> Iterator[dict]:
        """Stream one studio turn's events.

        The turn runs in the workshop whether or not anybody listens, so a
        connection that breaks or goes silent is opened again and the events go
        on after the last one that arrived.
        """
        path, name = f"/projects/{_inside(pid)}/turns", secrets.token_hex(8)
        body = {"message": message, "llm_token": llm_token, "look": look, "fresh": fresh,
                "look_only": look_only, "turn": name}
        seen, tries, asked, ended = 0, 0, False, False
        with self._changing(pid):
            while True:
                broke = ""
                try:
                    if not asked:
                        c = self._client(pid, SILENCE)
                        how = {"method": "POST", "url": path, "json": body}
                    else:
                        c = self._same_client(pid)
                        how = {"method": "GET", "url": f"{path}/{name}", "params": {"after": seen}}
                    with c, c.stream(**how) as r:
                        if r.status_code >= 400:
                            r.read()
                            if asked and r.status_code == 404:
                                break           # it never began, or its room is gone
                            if not asked or r.status_code < 500:
                                self._check(r)
                            broke = f"{r.status_code}"
                        else:
                            asked, told = True, time.monotonic()
                            for line in r.iter_lines():
                                if self._rooms and time.monotonic() - told > 30:
                                    told = time.monotonic()
                                    self._rooms.used(pid)
                                if line.startswith("data: "):
                                    e = json.loads(line[6:])
                                    seen, tries = seen + 1, 0
                                    ended = ended or e.get("kind") in ("done", "error")
                                    yield e
                except httpx.TransportError as e:
                    if not asked and isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
                        raise
                    asked, broke = True, type(e).__name__
                if ended:
                    return
                if tries >= COME_BACK:
                    break
                print(f"workshop: {pid}: the turn's connection ended early "
                      f"({broke or 'closed'}) after {seen} event(s) — asking again", flush=True)
                time.sleep(min(2 ** tries, 20))
                tries += 1
            yield {"kind": "error", "text": "the connection to the workspace was lost, and "
                                            "the turn could not be found again"}

    def _same_client(self, pid: str) -> httpx.Client:
        """To the room the turn runs in. Never opens another: a new one has only
        the last saved copy, and the turn would go on in the old one unseen."""
        if self._rooms:
            room = self._rooms.current(pid)
            if room is None or not room.url:
                raise httpx.ConnectError("the project has no room any more")
            return httpx.Client(base_url=room.url, timeout=httpx.Timeout(SILENCE, connect=10),
                                headers={"authorization": f"Bearer {room.token}"})
        return self._client(pid, SILENCE)
