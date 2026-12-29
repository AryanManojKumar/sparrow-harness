"""The studio turn: edit → build → look → one checkpoint, and every way it can fail.

The agent and the build are replaced by recorders, so each branch is reached
deterministically: a clean change, a build the agent repairs, a build it never
repairs (the change must vanish without a trace), and a polish that breaks a
change that had already built (the built change must survive).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sparrow import dossier
from sparrow.blackboard.schema import Blackboard
from sparrow.fixtures.ledgerline import BRIEF, CONSTRAINTS, DESIGN_SYSTEM
from sparrow.workshop import look, store, studio
from sparrow.workshop.config import WorkshopConfig


def _project(tmp: Path) -> store.Project:
    ws = tmp / "src-ws"
    (ws / "src/app").mkdir(parents=True)
    (ws / "src/app/page.tsx").write_text("home v1\n")
    (ws / "package.json").write_text("{}")
    proj = store.project(tmp / "root", "site-1")
    store.import_workspace(proj, store.pack(ws))
    return proj


class _Result:
    def __init__(self, text: str) -> None:
        self.final_response = text
        self.finish_reason = "completed"


class _Session:
    """Each prompt pops the next scripted action: (files to write, reply)."""

    def __init__(self, proj: store.Project, script: list[tuple[dict, str]]) -> None:
        self.proj, self.script, self.prompts = proj, list(script), []

    def run(self, prompt, on_notification=None):
        self.prompts.append(prompt)
        files, reply = self.script.pop(0) if self.script else ({}, studio.LOOKS_RIGHT)
        for rel, text in files.items():
            path = self.proj.workspace / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return _Result(reply)


class _Live:
    def __init__(self, session) -> None:
        self.session, self.last_used = session, 0.0


@pytest.fixture
def shop(tmp_path, monkeypatch):
    s = object.__new__(studio.Studio)
    s.cfg = WorkshopConfig(root=tmp_path / "root", token="t" * 32, deps=tmp_path,
                           node=tmp_path, llm_url="http://office/llm/v1")
    builds: list[bool] = []
    monkeypatch.setattr(studio, "build", lambda cfg, proj: {
        "ok": builds.pop(0) if builds else True, "seconds": 0, "log": "Type error: x"})
    monkeypatch.setattr(look, "shoot", lambda export, base, routes: [])
    return s, builds


def _turn(s, proj, session):
    events: list[dict] = []
    done = s._loop(_Live(session), proj, "Add a pricing page", events.append)
    return done, events


def test_a_clean_change_becomes_one_checkpoint(shop, tmp_path):
    s, _ = shop
    proj = _project(tmp_path)
    session = _Session(proj, [({"src/app/pricing/page.tsx": "pricing"}, "Added a pricing page.")])
    done, events = _turn(s, proj, session)
    assert done["checkpoint"] and not done["reverted"]
    assert done["changed"] == ["src/app/pricing/page.tsx"]
    assert [c["message"] for c in store.checkpoints(proj)] == [
        "Add a pricing page", "Imported the generated site"], "intermediate commits are squashed"


def test_a_build_the_agent_repairs_is_kept(shop, tmp_path):
    s, builds = shop
    builds += [False, True]
    proj = _project(tmp_path)
    session = _Session(proj, [({"src/app/pricing/page.tsx": "broken"}, "Added."),
                              ({"src/app/pricing/page.tsx": "fixed"}, "Fixed the build.")])
    done, events = _turn(s, proj, session)
    assert done["checkpoint"] and not done["reverted"]
    assert "Type error: x" in session.prompts[1], "the repair turn sees the build log"
    assert (proj.workspace / "src/app/pricing/page.tsx").read_text() == "fixed"
    assert {"kind": "status", "text": "fixing a build error"} in events


def test_a_change_that_never_builds_vanishes(shop, tmp_path):
    s, builds = shop
    builds += [False, False, False, True]   # three failures, then the restore build
    proj = _project(tmp_path)
    session = _Session(proj, [({"src/app/page.tsx": "home broken",
                                "src/app/new/page.tsx": "new"}, "Changed it."),
                              ({}, "Tried."), ({}, "Tried again.")])
    done, _ = _turn(s, proj, session)
    assert done["reverted"] and done["checkpoint"] is None and done["changed"] == []
    assert (proj.workspace / "src/app/page.tsx").read_text() == "home v1\n"
    assert not (proj.workspace / "src/app/new").exists()
    assert [c["message"] for c in store.checkpoints(proj)] == ["Imported the generated site"]


def test_a_polish_that_breaks_the_build_keeps_the_built_change(shop, tmp_path, monkeypatch):
    s, builds = shop
    builds += [True, False, False, True]    # change ok; polish fails twice; restore build
    monkeypatch.setattr(look, "shoot", lambda export, base, routes:
                        [{"route": "/", "part": 1, "of": 1, "data": "AAAA"}])
    proj = _project(tmp_path)
    session = _Session(proj, [({"src/app/page.tsx": "home v2"}, "Updated the home page."),
                              ({"src/app/page.tsx": "home v3 broken"}, "Polished spacing."),
                              ({}, "Tried to fix.")])
    done, _ = _turn(s, proj, session)
    assert not done["reverted"] and done["checkpoint"]
    assert (proj.workspace / "src/app/page.tsx").read_text() == "home v2"
    image_turn = session.prompts[1]
    assert any(b.get("type") == "image" for b in image_turn), "the agent is shown the page"


def test_no_change_means_no_checkpoint(shop, tmp_path):
    s, _ = shop
    proj = _project(tmp_path)
    done, _ = _turn(s, proj, _Session(proj, [({}, "That is already how it reads.")]))
    assert done["checkpoint"] is None and not done["reverted"]
    assert len(store.checkpoints(proj)) == 1


# ── routes to look at ──────────────────────────────────────────────────────

def test_routes_for_changed_files():
    assert look.routes_for(["src/app/pricing/page.tsx"]) == ["/pricing/"]
    assert look.routes_for(["src/components/sections/Footer.tsx"]) == ["/"]
    assert look.routes_for(["src/app/page.tsx"]) == ["/"]
    assert look.routes_for(["src/app/(marketing)/about/page.tsx",
                            "src/components/sections/Nav.tsx"]) == ["/", "/about/"]
    assert look.routes_for(["src/app/blog/[slug]/page.tsx"]) == ["/"]


# ── dossier ─────────────────────────────────────────────────────────────────

def _bb() -> Blackboard:
    return Blackboard(project_id="ledger", brief=BRIEF, constraints=CONSTRAINTS,
                      design_system=DESIGN_SYSTEM)


def test_dossier_carries_the_record_and_the_build_rules():
    content = {"hero": {"slots": {"headline": "Close the books", "stat": "40% faster"},
                        "provenance": {"headline": "drafted", "stat": "user_supplied"}}}
    text = dossier.render(_bb(), content, "/projects/ledger/preview")
    for c in CONSTRAINTS:
        assert f'"{c.text}"' in text, "constraints are verbatim"
    for color in DESIGN_SYSTEM.colors:
        assert f"`{color.token}`" in text
    assert DESIGN_SYSTEM.type_steps[0].classes in text
    assert "/projects/ledger/preview/assets/" in text
    assert "next/link" in text
    confirmed = text.split("Confirmed by the owner:")[1].split("Drafted")[0]
    assert "40% faster" in confirmed and "Close the books" not in confirmed


def test_dossier_is_read_only_history_aware_and_outside_checkpoints(tmp_path):
    proj = _project(tmp_path)
    (proj.workspace / "src/app/page.tsx").write_text("v2")
    store.checkpoint(proj, "Made the headline shorter")
    store.write_dossier(proj, "# Site\n")
    text = proj.dossier.read_text()
    assert "Made the headline shorter" in text and "Imported the generated site" not in text
    assert store.changed_files(proj) == [], "AGENTS.md is not part of the site's history"
    store.undo(proj)
    assert proj.dossier.is_file(), "undo does not roll back what the agent is told"


def test_a_model_that_never_answers_is_an_error_not_a_silent_done(shop, tmp_path):
    """Rate-limited upstream: the runtime ends the turn with finish_reason "error"
    and no text. That must surface, not read as "nothing needed changing"."""
    s, _ = shop
    proj = _project(tmp_path)

    class Silent:
        def run(self, prompt, on_notification=None):
            r = _Result("")
            r.finish_reason = "error"
            return r

    with pytest.raises(studio.ModelUnavailable):
        _turn(s, proj, Silent())


def test_a_look_only_turn_builds_and_shows_the_page_without_an_edit_first(shop, tmp_path,
                                                                        monkeypatch):
    s, _ = shop
    routes_seen: list = []
    monkeypatch.setattr(look, "shoot", lambda export, base, routes: routes_seen.append(routes)
                        or [{"route": "/", "part": 1, "of": 1, "data": "AAAA"}])
    proj = _project(tmp_path)
    store.save_asset(proj, "hero-1.png", b"stand-in")
    store.checkpoint(proj, "built on stand-ins")
    store.save_asset(proj, "hero-1.png", b"the real image", replace=True)
    session = _Session(proj, [({}, studio.LOOKS_RIGHT)])
    done = s._loop(_Live(session), proj, "The real images are in.", lambda e: None,
                   look_only=True)
    assert len(session.prompts) == 1, "the first prompt is the look, not an edit"
    assert session.prompts[0][0] == {"type": "text", "text": "The real images are in."}
    assert routes_seen == [["/"]]
    assert done["checkpoint"] and done["changed"] == ["public/assets/hero-1.png"]
    assert (proj.workspace / "public/assets/hero-1.png").read_bytes() == b"the real image"


# ── every turn in a new session, with a note of the earlier ones ───────────

def _studio_that_records_sessions(tmp_path, monkeypatch, replies):
    import threading
    proj = _project(tmp_path)
    opened: list[tuple[str, _Session]] = []

    class Harness:
        client = None

        def start_session(self, name):
            opened.append((name, _Session(proj, [replies.pop(0)])))
            return opened[-1][1]

        def close(self):
            pass

    monkeypatch.setattr(studio, "build", lambda cfg, p: {"ok": True, "seconds": 0, "log": ""})
    monkeypatch.setattr(look, "shoot", lambda export, base, routes: [])
    st = object.__new__(studio.Studio)
    st.cfg, st._live, st._locks = None, {}, {}
    st._guard, st._cancelled, st._full = threading.Lock(), set(), set()
    st._launch = lambda p, token: studio._Live(Harness(), None, token)
    return st, proj, opened


def test_each_owner_turn_starts_a_new_session_with_a_short_note(tmp_path, monkeypatch):
    """The homestay's turns resent the whole build with every call (90k-123k
    tokens, no caching upstream). Turns now start clean, told what came before."""
    st, proj, opened = _studio_that_records_sessions(tmp_path, monkeypatch, [
        ({"src/app/pricing/page.tsx": "pricing"}, "Added a pricing page."),
        ({"src/app/pricing/page.tsx": "pricing, bigger"}, "Made the prices larger."),
    ])
    first = list(st.turn(proj, "Add a pricing page", "tok"))
    second = list(st.turn(proj, "make them bigger", "tok"))
    assert first[-1]["kind"] == second[-1]["kind"] == "done"
    assert len(opened) == 2 and opened[0][0] != opened[1][0], "a new session each turn"
    assert all(name.startswith("turn-") for name, _ in opened)

    told_first = opened[0][1].prompts[0]
    assert told_first == "Add a pricing page", "nothing came before the first turn"
    told = opened[1][1].prompts[0]
    assert told.endswith("make them bigger")
    assert '"Add a pricing page" → changed src/app/pricing/page.tsx' in told
    assert 'You replied: "Added a pricing page."' in told
    assert "Add a pricing page" in told.split("Site history")[1], "the checkpoints are listed"
    assert len(told) < 2000, "a note, not a transcript"


def test_the_checkpoint_title_is_the_request_not_the_note(tmp_path, monkeypatch):
    st, proj, _ = _studio_that_records_sessions(tmp_path, monkeypatch, [
        ({"a.txt": "1"}, "Done."), ({"b.txt": "2"}, "Done again."),
    ])
    list(st.turn(proj, "First change", "tok"))
    list(st.turn(proj, "Second change", "tok"))
    assert store.checkpoints(proj, limit=1)[0]["message"] == "Second change"


def test_an_undo_between_turns_shows_in_the_note(tmp_path, monkeypatch):
    """A reply that says "added a pricing page" may describe a page the owner
    since removed; the checkpoint list says so."""
    st, proj, opened = _studio_that_records_sessions(tmp_path, monkeypatch, [
        ({"src/app/pricing/page.tsx": "pricing"}, "Added a pricing page."),
        ({}, "Nothing to do."),
    ])
    list(st.turn(proj, "Add a pricing page", "tok"))
    store.undo(proj)
    list(st.turn(proj, "how does it look", "tok"))
    assert "Undid: Add a pricing page" in opened[1][1].prompts[0]


def test_a_fix_list_gets_no_history(tmp_path, monkeypatch):
    st, proj, opened = _studio_that_records_sessions(tmp_path, monkeypatch, [
        ({"a.txt": "1"}, "Done."), ({"b.txt": "2"}, "Fixed."),
    ])
    list(st.turn(proj, "First change", "tok"))
    list(st.turn(proj, "Fix these findings", "tok", fresh=True))
    name, session = opened[1]
    assert name.startswith("task-") and session.prompts[0] == "Fix these findings"


def test_a_broken_change_is_remembered_as_undone(tmp_path, monkeypatch):
    st, proj, opened = _studio_that_records_sessions(tmp_path, monkeypatch, [
        ({"a.txt": "broken"}, "Tried."), ({}, "Ok."),
    ])
    results = iter([False, False, False, True, True, True, True])
    monkeypatch.setattr(studio, "build", lambda cfg, p: {"ok": next(results), "seconds": 0, "log": "x"})
    # the repair prompts land in the same session; give it replies for them
    list(st.turn(proj, "Try something", "tok"))
    list(st.turn(proj, "again", "tok"))
    assert "it broke the build and was undone" in opened[1][1].prompts[0]


def test_a_damaged_notes_file_is_not_a_crash(tmp_path):
    proj = _project(tmp_path)
    proj.turns.write_text('not json\n[1]\n{"request": "Add FAQ", "changed": ["x"], "reply": ""}\n')
    note = studio.history(proj)
    assert '"Add FAQ" → changed x.' in note and "You replied" not in note


def test_a_site_with_studio_history_but_no_notes_still_gets_a_note(tmp_path):
    """Sites edited before the notes existed: the checkpoints say what happened."""
    proj = _project(tmp_path)
    (proj.workspace / "x.txt").write_text("1")
    store.checkpoint(proj, "Add gentle scroll motion")
    note = studio.history(proj)
    assert "Add gentle scroll motion" in note and "(no notes kept yet)" in note
    assert "Imported the generated site" not in note


def test_a_new_import_starts_with_a_clean_slate(tmp_path):
    """A resumed build must not be told about turns on the workspace it replaced."""
    proj = _project(tmp_path)
    (proj.workspace / "x.txt").write_text("1")
    store.checkpoint(proj, "Old change")
    studio.remember(proj, "Old change", {"kind": "done", "reply": "ok", "changed": ["x.txt"]})
    ws = tmp_path / "again"
    (ws / "src/app").mkdir(parents=True)
    (ws / "src/app/page.tsx").write_text("home v2\n")
    store.import_workspace(proj, store.pack(ws))
    assert studio.history(proj) == ""
    assert (proj.dir / "turns.prev.jsonl").is_file(), "kept beside it for debugging"


def _two_versions(tmp_path, monkeypatch, fails=()):
    """A site with a second version, and a build that writes `out` from the page."""
    from sparrow.workshop.app import create_app
    from fastapi.testclient import TestClient
    cfg = WorkshopConfig(root=tmp_path / "root", token="t" * 32, deps=tmp_path,
                         node=tmp_path, llm_url="http://office/llm/v1")
    proj = _project(tmp_path)
    seen: list[bool] = []

    def build(cfg, p):
        seen.append(s.busy(p.pid))
        text = (p.workspace / "src/app/page.tsx").read_text()
        if text in fails:
            return {"ok": False, "seconds": 0, "log": "Type error: x"}
        p.export.mkdir(exist_ok=True)
        (p.export / "index.html").write_text(text)
        return {"ok": True, "seconds": 0, "log": ""}

    monkeypatch.setattr(studio, "build", build)
    s = object.__new__(studio.Studio)
    s.cfg, s._live, s._locks, s._guard = cfg, {}, {}, studio.threading.Lock()
    s._cancelled, s._full = set(), set()
    (proj.workspace / "src/app/page.tsx").write_text("home v2\n")
    store.checkpoint(proj, "Second")
    build(cfg, proj)
    seen.clear()
    client = TestClient(create_app(cfg, studio=s), headers={"authorization": "Bearer " + "t" * 32})
    return s, proj, client, seen


@pytest.mark.parametrize("how", ["undo", "restore"])
def test_going_back_also_changes_the_built_page(tmp_path, monkeypatch, how):
    _, proj, client, seen = _two_versions(tmp_path, monkeypatch)
    first = store.checkpoints(proj)[-1]["id"]
    r = client.post("/projects/site-1/" + ("undo" if how == "undo" else f"restore/{first}"))
    assert r.status_code == 200 and r.json()["checkpoint"]
    assert (proj.export / "index.html").read_text() == "home v1\n"
    assert seen == [True], "no change may start while the page is built"


def test_a_version_that_does_not_build_is_not_gone_back_to(tmp_path, monkeypatch):
    s, proj, client, _ = _two_versions(tmp_path, monkeypatch, fails=("home v1\n",))
    was = store.checkpoints(proj)
    r = client.post("/projects/site-1/undo")
    assert r.status_code == 400 and "left as it was" in r.text
    assert store.checkpoints(proj) == was
    assert (proj.workspace / "src/app/page.tsx").read_text() == "home v2\n"
    assert (proj.export / "index.html").read_text() == "home v2\n"
    assert not s.busy("site-1")


def test_an_undo_waits_for_a_running_change(tmp_path, monkeypatch):
    s, proj, client, _ = _two_versions(tmp_path, monkeypatch)
    with s._lock("site-1"):
        assert client.post("/projects/site-1/undo").status_code == 409
    assert len(store.checkpoints(proj)) == 2
