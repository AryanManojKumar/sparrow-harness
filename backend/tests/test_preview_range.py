"""A video in a studio-held site plays: Range requests reach the workshop.

A <video> reads an MP4 in pieces, often its index at the end first. The office
relayed preview files from the workshop without the browser's Range header and
always answered 200 with the whole file, so Chrome failed every generated
video ("FFmpegDemuxer: data source error") and the hero showed its poster.
"""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import make_run

VIDEO = bytes(range(256)) * 40          # 10 KB standing in for an MP4


class _Shop:
    """Answers like the workshop's FileResponse: 206 for a Range, 200 without."""

    seen: list = []

    def preview(self, pid, path, range_=None):
        type(self).seen.append(range_)
        if range_:
            start, end = (int(x) for x in range_.removeprefix("bytes=").split("-"))
            if start >= len(VIDEO):
                return httpx.Response(416, headers={"content-range": f"bytes */{len(VIDEO)}"})
            return httpx.Response(206, content=VIDEO[start:end + 1], headers={
                "content-type": "video/mp4",
                "content-range": f"bytes {start}-{end}/{len(VIDEO)}"})
        return httpx.Response(200, content=VIDEO, headers={"content-type": "video/mp4"})


@pytest.fixture
def client(tmp_path, monkeypatch):
    import sparrow.api as api
    api._RUNS.clear()
    make_run(tmp_path, {"hero": "x"}, pid="p1")
    (tmp_path / "projects/p1/studio.json").write_text("{}")      # held by the workshop
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    monkeypatch.setattr(api, "Workshop", _Shop)
    _Shop.seen = []
    return TestClient(api.app)


def test_a_range_request_is_passed_on_and_answered_206(client):
    r = client.get("/projects/p1/preview/assets/hero.mp4",
                   headers={"Range": "bytes=10000-10239"})
    assert _Shop.seen == ["bytes=10000-10239"]
    assert r.status_code == 206
    assert r.headers["content-range"] == f"bytes 10000-10239/{len(VIDEO)}"
    assert r.content == VIDEO[10000:10240]
    assert r.headers["accept-ranges"] == "bytes"


def test_without_a_range_the_whole_file_comes_back(client):
    r = client.get("/projects/p1/preview/assets/hero.mp4")
    assert r.status_code == 200 and r.content == VIDEO
    assert r.headers["accept-ranges"] == "bytes", "tells the browser it may ask for pieces"


def test_a_range_past_the_end_is_416_not_a_500(client):
    r = client.get("/projects/p1/preview/assets/hero.mp4",
                   headers={"Range": f"bytes={len(VIDEO) + 10}-{len(VIDEO) + 20}"})
    assert r.status_code == 416
