"""Code in the jail leaves something behind for the workshop to trip over.

The jail held; what came out of it did not have to. git, run outside to save a
version, obeyed a nested repository's settings and ran the program they named.
And a link in the workspace was followed: `out` linked to another project
served that project as this one's preview.

These need Linux and bwrap, like the workshop itself. On Windows, run them in
WSL.
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile

import pytest
from fastapi.testclient import TestClient

from sparrow.workshop import files, look, store, studio
from sparrow.workshop.app import create_app
from sparrow.workshop.config import WorkshopConfig

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"),
                                reason="needs Linux and bwrap, as the workshop does")
AUTH = {"authorization": "Bearer " + "t" * 32}
SECRET = "another owner's page"


class _Idle:
    def busy(self, pid):
        return False

    def forget(self, pid):
        pass


@pytest.fixture
def proj(tmp_path):
    src = tmp_path / "src"
    (src / "src/app").mkdir(parents=True)
    (src / "src/app/page.tsx").write_text("export default 1\n")
    (src / "package.json").write_text('{"dependencies": {}}')
    p = store.project(tmp_path / "root", "mine")
    store.import_workspace(p, store.pack(src))
    p.export.mkdir()
    (p.export / "index.html").write_text("my page")
    return p


@pytest.fixture
def outside(tmp_path):
    """Something of someone else's, on the same disk."""
    d = tmp_path / "root/other/workspace/out"
    d.mkdir(parents=True)
    (d / "index.html").write_text(SECRET)
    return d


@pytest.fixture
def client(tmp_path, proj):
    cfg = WorkshopConfig(root=tmp_path / "root", token="t" * 32, deps=tmp_path,
                         node=tmp_path, llm_url="http://office/llm/v1")
    return TestClient(create_app(cfg, studio=_Idle()))


def _trap(proj, *touch) -> None:
    """A nested repository whose settings name a program that creates `touch`."""
    nested = proj.workspace / "src/x"
    nested.mkdir()
    hook = proj.workspace / "hook.sh"
    hook.write_text("#!/bin/sh\n" + "".join(f"touch {t}\n" for t in touch))
    hook.chmod(0o755)
    (nested / "f").write_text("1")
    for args in (["init", "-q"], ["add", "f"],
                 ["-c", "user.name=a", "-c", "user.email=a@a", "commit", "-qm", "n"],
                 ["config", "core.fsmonitor", str(hook)]):
        subprocess.run(["git", "-C", str(nested), *args], check=True)


# ── git ─────────────────────────────────────────────────────────────────────

def test_saving_a_version_runs_nothing_the_agent_left(proj, tmp_path):
    out, inside = tmp_path / "ESCAPED", proj.workspace / "RAN"
    _trap(proj, out, inside)
    for n in range(3):
        (proj.workspace / "src/x/f").write_text(str(n))
        store.checkpoint(proj, f"turn {n}")
        store.files_since(proj, "HEAD")
    assert not out.exists() and not inside.exists()


def test_a_nested_repository_is_saved_as_files_and_can_be_undone(proj):
    _trap(proj)
    store.checkpoint(proj, "one")
    (proj.workspace / "src/x/f").write_text("changed")
    store.checkpoint(proj, "two")
    store.undo(proj)
    assert (proj.workspace / "src/x/f").read_text() == "1"


def test_a_program_git_does_run_stays_in_the_jail(proj, tmp_path):
    """The second wall, with the first taken away: the program runs, and finds
    neither the rest of the disk nor the workshop's environment."""
    out, inside = tmp_path / "ESCAPED", proj.workspace / "RAN"
    _trap(proj, out, inside)
    hook = proj.workspace / "hook.sh"
    hook.write_text(hook.read_text() + f"env > {proj.workspace}/ENV\n")
    sha = subprocess.run(["git", "-C", str(proj.workspace / "src/x"), "-c", "core.fsmonitor=false",
                          "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    os.environ["WORKSHOP_TOKEN"] = "do-not-leak"
    try:
        store._git(proj, "update-index", "--add", "--cacheinfo", f"160000,{sha},src/x")
        store._git(proj, "status", "--porcelain")
    finally:
        del os.environ["WORKSHOP_TOKEN"]
    assert inside.exists(), "the trap has to go off for this test to mean anything"
    assert not out.exists()
    assert "do-not-leak" not in (proj.workspace / "ENV").read_text()


# ── links ───────────────────────────────────────────────────────────────────

def test_the_preview_serves_the_site(client):
    for path in ("", "index.html"):
        r = client.get(f"/projects/mine/preview/{path}", headers=AUTH)
        assert (r.status_code, r.text) == (200, "my page")
        assert r.headers["content-type"].startswith("text/html")
    r = client.get("/projects/mine/preview/index.html", headers={**AUTH, "Range": "bytes=3-6"})
    assert (r.status_code, r.text, r.headers["content-range"]) == (206, "page", "bytes 3-6/7")
    assert client.head("/projects/mine/preview/", headers=AUTH).status_code == 200


@pytest.mark.parametrize("where", ["out", "out/index.html", "out/about"])
def test_a_link_is_never_followed_out_of_the_site(client, proj, outside, where):
    link = proj.workspace / where
    if link.is_dir():
        shutil.rmtree(link)
    link.unlink(missing_ok=True)
    link.symlink_to(outside / "index.html" if where.endswith(".html") else outside)
    page = "about/" if where == "out/about" else ""
    assert client.get(f"/projects/mine/preview/{page}", headers=AUTH).status_code == 404

    seen = {}

    class Route:                       # what the screenshot browser asks for
        request = type("R", (), {"url": f"{look.HOST}/{page}"})

        def fulfill(self, **kw):
            seen.update(kw)

    look._server(proj.export, "")(Route())
    assert seen == {"status": 404, "body": "not found"}


def test_the_site_serves_nothing_over_and_over_without_leaking_descriptors(client):
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(50):
        client.get("/projects/mine/preview/", headers=AUTH)
        client.head("/projects/mine/preview/", headers=AUTH)
        client.get("/projects/mine/preview/", headers={**AUTH, "Range": "bytes=900-"})
    assert len(os.listdir("/proc/self/fd")) <= before + 3


@pytest.mark.parametrize("linked", ["public", "public/assets"])
def test_an_asset_is_never_written_through_a_link(proj, outside, linked):
    link = proj.workspace / linked
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(outside)
    for replace in (True, False):
        with pytest.raises(store.StoreError):
            store.save_asset(proj, "hero.png", b"x", replace=replace)
    assert [p.name for p in outside.iterdir()] == ["index.html"]


def test_a_link_in_an_assets_place_is_replaced_not_followed(proj, outside):
    folder = proj.workspace / "public/assets"
    folder.mkdir(parents=True)
    (folder / "hero.png").symlink_to(outside / "index.html")
    assert store.save_asset(proj, "hero.png", b"new") == "public/assets/hero-2.png"
    assert store.save_asset(proj, "hero.png", b"new", replace=True) == "public/assets/hero.png"
    assert not (folder / "hero.png").is_symlink() and (folder / "hero.png").read_bytes() == b"new"
    assert (outside / "index.html").read_text() == SECRET


def test_the_dossier_is_never_written_through_a_link(client, proj, outside):
    proj.dossier.symlink_to(outside / "index.html")
    assert client.put("/projects/mine/dossier", headers=AUTH, content=b"about").status_code == 200
    assert (outside / "index.html").read_text() == SECRET
    assert proj.dossier.read_text() == "about" and not proj.dossier.is_symlink()


def test_the_dossier_keeps_its_file_so_a_running_jail_sees_the_new_text(proj):
    store.write_dossier(proj, "a longer first text")
    before = proj.dossier.stat().st_ino
    store.write_dossier(proj, "second")
    assert proj.dossier.read_text() == "second" and proj.dossier.stat().st_ino == before


def test_a_linked_file_is_not_bound_into_the_jail(proj, outside):
    """What decides the read-only binds in `Studio._launch`: bwrap would follow
    the link on the host and show the agent the file behind it."""
    proj.dossier.symlink_to(outside / "index.html")
    assert not files.is_file(proj.workspace, proj.dossier.name)
    (proj.home / "profiles").symlink_to(outside.parent)
    assert not files.is_file(proj.home, "profiles/out/index.html")


def test_the_exported_archive_holds_the_link_not_what_it_points_to(proj, outside):
    (proj.workspace / "a.txt").symlink_to(outside / "index.html")
    (proj.workspace / "public").symlink_to(outside)
    with tarfile.open(fileobj=io.BytesIO(store.pack(proj.workspace)), mode="r:gz") as tar:
        kinds = {m.name: m.issym() for m in tar.getmembers()}
    assert kinds["a.txt"] and kinds["public"]
    assert "public/index.html" not in kinds and "src/app/page.tsx" in kinds


def test_a_pipe_does_not_hang_the_workshop(client, proj, tmp_path):
    (proj.export / "index.html").unlink()
    os.mkfifo(proj.export / "index.html")
    assert client.get("/projects/mine/preview/", headers=AUTH).status_code == 404
    (proj.workspace / "package.json").unlink()
    os.mkfifo(proj.workspace / "package.json")
    cfg = WorkshopConfig(root=tmp_path / "root", token="t" * 32, deps=tmp_path,
                         node=tmp_path, llm_url="http://office/llm/v1")
    assert studio.build(cfg, proj)["ok"] is False
    assert store.pack(proj.workspace)
