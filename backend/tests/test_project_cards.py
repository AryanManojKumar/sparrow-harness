"""What the home screen says about a finished site.

Once handed to the studio a site lives in the workshop, and the office holds no
export. The listing looked for one, so every finished site was a card with no
picture reading "Stopped at verify".
"""
from __future__ import annotations

import os
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_run
from sparrow import gateway
from sparrow.workshop.client import WorkshopError


class _Workshop:
    shots = 0
    down = False

    def still(self, pid):
        if self.down:
            raise WorkshopError(502, "the workshop is not reachable")
        type(self).shots += 1
        return b"\xff\xd8\xff picture %d" % self.shots

    def undo(self, pid):
        return {"checkpoint": "c1"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    import sparrow.api as api
    make_run(tmp_path, {"hero": "x"}, pid="p1")
    for module in (api, gateway):
        monkeypatch.setattr(module, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    monkeypatch.setattr(api, "Workshop", _Workshop)
    _Workshop.shots, _Workshop.down = 0, False
    return TestClient(api.app)


def _hand_over(tmp_path, age=60.0):
    f = tmp_path / "projects" / "p1" / "studio.json"
    f.write_text("{}")
    os.utime(f, (time.time() - age,) * 2)


def _row(client):
    return client.get("/v1/projects").json()["items"][0]


def test_a_site_in_the_studio_is_listed_as_built(client, tmp_path):
    before = _row(client)
    assert (before["in_studio"], before["has_preview"], before["thumb_version"]) == (False, False, 0)
    _hand_over(tmp_path)
    after = _row(client)
    assert after["in_studio"] and after["has_preview"] and after["thumb_version"]


def test_its_picture_is_taken_once_and_again_after_a_change(client, tmp_path):
    _hand_over(tmp_path)
    first = client.get("/v1/projects/p1/thumb")
    assert first.headers["content-type"] == "image/jpeg"
    assert client.get("/v1/projects/p1/thumb").content == first.content
    assert _Workshop.shots == 1
    was = _row(client)["thumb_version"]
    assert client.post("/v1/projects/p1/studio/restores",
                       json={"checkpoint_id": "previous"}).status_code == 201
    assert _row(client)["thumb_version"] > was
    assert client.get("/v1/projects/p1/thumb").content != first.content


def test_a_workshop_that_is_down_leaves_the_last_picture(client, tmp_path):
    _hand_over(tmp_path)
    _Workshop.down = True
    assert client.get("/v1/projects/p1/thumb").status_code == 503
    _Workshop.down = False
    kept = client.get("/v1/projects/p1/thumb").content
    time.sleep(0.02)            # a file's date on Linux can be a few ms behind the clock
    gateway.site_changed("p1")
    _Workshop.down = True
    r = client.get("/v1/projects/p1/thumb")
    assert r.content == kept and r.headers["cache-control"] == "no-store"
