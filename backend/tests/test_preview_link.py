"""A built site is shown on its own address, opened by the key in its name."""
from __future__ import annotations

import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from conftest import make_run
from sparrow import auth, preflight, preview_link


@pytest.fixture
def client(tmp_path, monkeypatch):
    import sparrow.api as api
    for pid in ("p1", "p2"):
        out = make_run(tmp_path, {"hero": "x"}, pid=pid).workspace / "out"
        out.mkdir(parents=True, exist_ok=True)
        (out / "index.html").write_text(f"<html>{pid}</html>")
        auth.write_access(tmp_path / "projects" / pid, "google-oauth2|alice")
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    monkeypatch.setenv("GATEWAY_SECRET", "s" * 40)
    monkeypatch.setenv("SPARROW_PREVIEW_URL", "https://sites.example.net")
    return TestClient(api.app)


def _key(pid):
    return urlsplit(preview_link.url(pid)).hostname.split(".")[0]


def test_the_key_opens_its_own_project_without_a_session(client, monkeypatch):
    monkeypatch.delenv("SPARROW_AUTH")
    monkeypatch.setenv("AUTH0_DOMAIN", "x.example")
    monkeypatch.setenv("AUTH0_AUDIENCE", "a")
    head = {preview_link.HEADER: _key("p1")}
    r = client.get("/projects/p1/preview/", headers=head)
    assert r.status_code == 200 and "p1" in r.text
    assert client.get("/projects/p2/preview/", headers=head).status_code == 404
    assert client.get("/projects/p1/preview/").status_code == 401
    assert client.get("/v1/projects/p1", headers=head).status_code == 401, "previews only"
    for bad in ("", "p-", "p-" + "a" * 32, "é"):
        assert client.get("/projects/p1/preview/",
                          headers={preview_link.HEADER: bad.encode()}).status_code == 404


def test_a_key_dies_after_two_days(client, monkeypatch):
    key, now = _key("p1"), time.time()
    monkeypatch.setattr(preview_link.time, "time", lambda: now + preview_link.DAY)
    assert preview_link.valid("p1", key)
    monkeypatch.setattr(preview_link.time, "time", lambda: now + 2 * preview_link.DAY)
    assert not preview_link.valid("p1", key)


def test_the_console_is_told_the_address(client):
    url = client.get("/v1/projects/p1").json()["preview_url"]
    assert urlsplit(url).hostname.endswith(".sites.example.net")
    assert urlsplit(url).path == "/projects/p1/preview/"
    rows = {p["project_id"]: p for p in client.get("/v1/projects").json()["items"]}
    assert rows["p1"]["preview_url"] == url != rows["p2"]["preview_url"]


def test_without_a_secret_there_is_no_address_and_no_key_fits(client, monkeypatch):
    key = _key("p1")
    monkeypatch.delenv("GATEWAY_SECRET")
    assert preview_link.url("p1") is None and not preview_link.valid("p1", key)


@pytest.mark.parametrize("url,required", [
    ("", True), ("http://localhost:3000", True), ("https://sites.sparrow.example", False)])
def test_the_server_check_wants_a_separate_domain(url, required):
    from test_preflight import ENV, WEB
    found = [m for m in preflight.office({**ENV, "SPARROW_PREVIEW_URL": url}, WEB)
             if m.what == "SPARROW_PREVIEW_URL"]
    assert [m.required for m in found] == [required]


def test_only_listed_sites_open_without_signing_in(client, monkeypatch):
    monkeypatch.delenv("SPARROW_AUTH")
    monkeypatch.setenv("AUTH0_DOMAIN", "x.example")
    monkeypatch.setenv("AUTH0_AUDIENCE", "a")
    assert client.get("/showcase/lodge").status_code == 404, "nothing listed"
    monkeypatch.setenv("SPARROW_SHOWCASE", "lodge=p1, gone=nope, bad=../p2,=p2,p2")
    url = client.get("/showcase/lodge").json()["url"]
    assert url == preview_link.url("p1")
    key = urlsplit(url).hostname.split(".")[0]
    assert client.get("/projects/p1/preview/", headers={preview_link.HEADER: key}).status_code == 200
    for name in ("p1", "p2", "gone", "bad"):
        assert client.get(f"/showcase/{name}").status_code == 404
