"""The office's side of the workshop contract.

Plain httpx against the workshop's HTTP API — the office never imports the
agent SDK and never touches a workspace the workshop holds. Configured by
WORKSHOP_URL and WORKSHOP_TOKEN in the office's environment.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

import httpx

from sparrow.workshop.store import pack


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
        self.url = (url or os.environ.get("WORKSHOP_URL") or "http://127.0.0.1:8100").rstrip("/")
        token = token or os.environ.get("WORKSHOP_TOKEN")
        if not token:
            raise WorkshopError(503, "WORKSHOP_TOKEN is not set in the office environment")
        self._headers = {"authorization": f"Bearer {token}"}

    def _client(self, timeout: float = 60) -> httpx.Client:
        return httpx.Client(base_url=self.url, headers=self._headers,
                            timeout=httpx.Timeout(timeout, connect=10))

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
        with self._client() as c:
            return self._check(c.get(f"/projects/{_inside(pid)}")).json()

    def push(self, pid: str, workspace: Path) -> dict:
        with self._client(300) as c:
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
        with self._client() as c:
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
        with self._client() as c:
            return c.get(f"/projects/{_inside(pid)}/preview/{_inside(path)}",
                         headers={"Range": range_} if range_ else None)

    def pull(self, pid: str) -> bytes:
        with self._client(300) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/workspace")).content

    def build(self, pid: str) -> dict:
        with self._client(400) as c:
            return self._check(c.post(f"/projects/{_inside(pid)}/build")).json()

    def put_asset(self, pid: str, name: str, data: bytes, replace: bool = False) -> dict:
        with self._client(120) as c:
            return self._check(c.put(f"/projects/{_inside(pid)}/assets/{_inside(name)}", content=data,
                                     params={"replace": "true"} if replace else None,
                                     headers={"content-type": "application/octet-stream"})).json()

    def pages(self, pid: str) -> list[str]:
        with self._client() as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/pages")).json()

    def links(self, pid: str) -> list[dict]:
        with self._client() as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/links")).json()

    def shots(self, pid: str, route: str = "/") -> list[dict]:
        with self._client(120) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/shots", params={"route": route})).json()

    def still(self, pid: str) -> bytes:
        with self._client(120) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/still")).content

    def measure(self, pid: str, route: str = "/") -> dict:
        with self._client(180) as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/measure",
                                     params={"route": route})).json()

    def cancel(self, pid: str) -> bool:
        """Stop the project's running turn; True if one was running."""
        with self._client() as c:
            return bool(self._check(c.post(f"/projects/{_inside(pid)}/cancel")).json().get("stopped"))

    def checkpoints(self, pid: str) -> list[dict]:
        with self._client() as c:
            return self._check(c.get(f"/projects/{_inside(pid)}/checkpoints")).json()

    def undo(self, pid: str) -> dict:
        with self._client() as c:
            return self._check(c.post(f"/projects/{_inside(pid)}/undo")).json()

    def restore(self, pid: str, cid: str) -> dict:
        with self._client() as c:
            return self._check(c.post(f"/projects/{_inside(pid)}/restore/{_inside(cid)}")).json()

    def turn(self, pid: str, message: str, llm_token: str,
             look: bool = True, fresh: bool = False,
             look_only: bool = False) -> Iterator[dict]:
        """Stream one studio turn's events."""
        with self._client(None) as c:
            with c.stream("POST", f"/projects/{_inside(pid)}/turns",
                          json={"message": message, "llm_token": llm_token,
                                "look": look, "fresh": fresh,
                                "look_only": look_only}) as r:
                if r.status_code >= 400:
                    r.read()
                    self._check(r)
                for line in r.iter_lines():
                    if line.startswith("data: "):
                        yield json.loads(line[6:])
