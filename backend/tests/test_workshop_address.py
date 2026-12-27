"""A request about one project never reaches another one in the workshop.

The office holds one token for every project, so the address is what keeps them
apart. httpx resolves `..` before sending: a preview link to one site could
download any other, and a restore could undo it.
"""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import make_run
from sparrow.workshop.client import Workshop, WorkshopError

ESCAPES = ["../../other/workspace", "..", "a/../../../other/workspace", "./x",
           "..\\..\\other\\workspace"]


@pytest.fixture
def sent(monkeypatch):
    """Every request the office makes to the workshop, as it goes on the wire."""
    seen: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.raw_path.decode()))
        return httpx.Response(200, json={"checkpoint": "c", "checkpoints": []})

    monkeypatch.setattr(Workshop, "_client", lambda self, pid, timeout=60: httpx.Client(
        base_url="http://workshop", transport=httpx.MockTransport(answer)))
    monkeypatch.setenv("WORKSHOP_TOKEN", "t" * 40)
    return seen


@pytest.fixture
def client(tmp_path, monkeypatch, sent):
    import sparrow.api as api
    api._RUNS.clear()
    make_run(tmp_path, {"hero": "x"}, pid="mine")
    (tmp_path / "projects/mine/studio.json").write_text("{}")    # held by the workshop
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    return TestClient(api.app)


@pytest.mark.parametrize("value", ESCAPES)
def test_no_call_leaves_its_own_project(sent, value):
    shop = Workshop()
    for call in (lambda: shop.preview("mine", value), lambda: shop.restore("mine", value),
                 lambda: shop.put_asset("mine", value, b""), lambda: shop.info(value)):
        with pytest.raises(WorkshopError):
            call()
    assert sent == []


@pytest.mark.parametrize("path", ["..%2F..%2Fother%2Fworkspace", "x%2F..%2F..%2F..%2Fother%2Fworkspace",
                                  "..%5C..%5Cother%5Cworkspace"])
def test_a_preview_link_opens_only_its_own_site(client, sent, path):
    assert client.get(f"/projects/mine/preview/{path}").status_code == 404
    assert sent == []


def test_a_restore_changes_only_its_own_site(client, sent):
    r = client.post("/v1/projects/mine/studio/restores",
                    json={"checkpoint_id": "../../other/undo"})
    assert r.status_code == 404
    assert sent == []


def test_ordinary_addresses_still_arrive(client, sent):
    for path in ("", "about/", "_next/static/chunks/%5Bslug%5D-1.js", "assets/my%20photo.jpg",
                 "a%3Fb.png", "notes..txt"):
        assert client.get(f"/projects/mine/preview/{path}").status_code == 200
    root = "/projects/mine/preview/"
    assert [p for _, p in sent] == [root, root + "about/", root + "_next/static/chunks/%5Bslug%5D-1.js",
                                    root + "assets/my%20photo.jpg", root + "a%3Fb.png", root + "notes..txt"]


def test_an_office_held_export_does_not_open_its_neighbours(client, tmp_path):
    (tmp_path / "projects/mine/studio.json").unlink()
    ws = tmp_path / "projects/mine/workspace"
    for d in ("out", "out-old"):
        (ws / d).mkdir(parents=True, exist_ok=True)
        (ws / d / "index.html").write_text(d)
    assert client.get("/projects/mine/preview/index.html").text == "out"
    assert client.get("/projects/mine/preview/..%2Fout-old%2Findex.html").status_code == 403
