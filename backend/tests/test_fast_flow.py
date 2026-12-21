"""The fast flow: a first version with nobody asked, the questions after it.

The gated flow stops twice before anything is built — three directions to
choose between, then every image and every invented fact. The fast flow
decides each of those itself and keeps the material questions for when there
is a page to ask them on. What is under test is that it decides what the
gated flow's rules allow and nothing else: a logo is never generated, a
portrait never generated, an invented fact never shipped, an owner's file
always used.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest

from sparrow import agent_build, source_cache, steps

from conftest import drain
from test_asset_gate import png, project


def fast_project(tmp_path, briefs):
    run = project(tmp_path, briefs)
    (run.dir / steps.FLOW).write_text("fast")
    return run


def test_a_project_without_the_file_is_gated(tmp_path):
    run = project(tmp_path, {"hero": ["a product shot"]})
    assert not steps.fast(run)
    (run.dir / steps.FLOW).write_text("gated")
    assert not steps.fast(run)
    (run.dir / steps.FLOW).write_text("fast")
    assert steps.fast(run)


def test_the_fast_gate_does_not_stop(tmp_path):
    run = fast_project(tmp_path, {"nav": ["the company wordmark"],
                                  "hero": ["a product shot"],
                                  "feature-grid": ["a product shot"]})
    events, gate = drain(steps.step_asset_gate(run))
    assert gate is None, "the fast flow asks nothing before the first version"
    assert events and events[-1].kind == "done"


def test_each_kind_gets_the_answer_its_rules_allow(tmp_path):
    run = fast_project(tmp_path, {"nav": ["the company wordmark"],
                                  "hero": ["a product shot"]})
    drain(steps.step_asset_gate(run))
    plan = {a["id"]: a["decision"] for a in steps.load_plan(run)}
    assert plan["nav-logo"] == "wordmark", "a logo is never generated"
    assert plan["hero-1"] == "generate"


def test_a_portrait_is_left_out_and_a_planned_video_is_made():
    assert steps.fast_decision({"id": "a", "kind": "portrait", "upload": None}) == "skip"
    assert steps.fast_decision({"id": "l", "kind": "logo", "upload": None}) == "wordmark"
    # A video slot exists only when the sources measurably use video.
    assert steps.fast_decision({"id": "v", "kind": "video", "upload": None}) == "generate"


def test_a_file_the_owner_already_gave_is_used(tmp_path):
    run = fast_project(tmp_path, {"hero": ["a product shot"]})
    steps.record_upload(run, "hero-1", "shot.png", png())
    drain(steps.step_asset_gate(run))
    plan = {a["id"]: a["decision"] for a in steps.load_plan(run)}
    assert plan["hero-1"] == "upload"
    follow = steps.load_followups(run)
    assert all(o.get("asset_id") != "hero-1" for o in follow["options"]), \
        "a slot the owner filled has nothing left to ask"


def test_every_other_question_is_kept_with_what_was_used(tmp_path):
    run = fast_project(tmp_path, {"nav": ["the company wordmark"],
                                  "hero": ["a product shot"]})
    drain(steps.step_asset_gate(run))
    follow = steps.load_followups(run)
    assert follow["answered"] is False
    used = {o["asset_id"]: o["used"] for o in follow["options"] if "asset_id" in o}
    assert used == {"nav-logo": "wordmark", "hero-1": "generate"}
    assert all(o["choices"] for o in follow["options"]), \
        "each question keeps the choices the material gate would have offered"


def test_the_gated_flow_still_stops(tmp_path):
    run = project(tmp_path, {"hero": ["a product shot"]})
    _events, gate = drain(steps.step_asset_gate(run))
    assert gate is not None and gate.gate.value == "gate:assets"
    assert not (run.dir / steps.FOLLOWUPS).exists()


def test_a_followup_answer_for_something_never_asked_is_refused(tmp_path):
    run = fast_project(tmp_path, {"hero": ["a product shot"]})
    drain(steps.step_asset_gate(run))
    with pytest.raises(ValueError, match="not asked"):
        agent_build.followup_message(run, {"feature-9": "generate"}, {})


def test_answering_what_the_first_version_already_did_changes_nothing(tmp_path, monkeypatch):
    run = fast_project(tmp_path, {"nav": ["the company wordmark"],
                                  "hero": ["a product shot"]})
    drain(steps.step_asset_gate(run))
    monkeypatch.setattr("sparrow.workshop.client.Workshop.__init__",
                        lambda self, *a, **k: None)
    msg, done = agent_build.followup_message(
        run, {"nav-logo": "wordmark", "hero-1": "generate"}, {})
    assert msg == "" and done == []


def test_a_failed_image_can_be_asked_for_again(tmp_path, monkeypatch):
    """The homestay shipped six flat placeholders where generation failed, and
    answering "generate" in the follow-ups did nothing: it matched what the
    first version had "used"."""
    run = fast_project(tmp_path, {"nav": ["the company wordmark"],
                                  "hero": ["a product shot"]})
    drain(steps.step_asset_gate(run))
    (run.dir / steps.PENDING_ASSETS).write_text(json.dumps(["hero-1"]))   # still a stand-in
    monkeypatch.setattr("sparrow.workshop.client.Workshop.__init__",
                        lambda self, *a, **k: None)
    msg, done = agent_build.followup_message(
        run, {"nav-logo": "wordmark", "hero-1": "generate"}, {})
    assert done == ["hero-1"], "the wordmark is still a no-op; the failed image is not"
    assert "could not be made" in msg and "generate_asset" in msg

    agent_build.mark_followups(run, done)
    assert steps.pending_assets(run) == set(), "the agent replaces it now"


def test_the_console_is_told_which_generations_failed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sparrow import api

    run = fast_project(tmp_path, {"nav": ["the company wordmark"],
                                  "hero": ["a product shot"]})
    drain(steps.step_asset_gate(run))
    (run.dir / steps.PENDING_ASSETS).write_text(json.dumps(["hero-1"]))
    monkeypatch.setattr(api, "_run_for", lambda pid: run)
    monkeypatch.setattr(api, "PROJECTS", run.dir.parent)
    body = TestClient(api.app).get(f"/v1/projects/{run.dir.name}/followups").json()
    used = {o["asset_id"]: o["used"] for o in body["options"] if "asset_id" in o}
    assert used == {"nav-logo": "wordmark", "hero-1": "failed"}


def test_an_uploaded_logo_is_pushed_and_named_in_the_instruction(tmp_path, monkeypatch):
    run = fast_project(tmp_path, {"nav": ["the company wordmark"],
                                  "hero": ["a product shot"]})
    drain(steps.step_asset_gate(run))
    steps.record_upload(run, "nav-logo", "logo.png", png())
    pushed = {}

    class WS:
        def __init__(self, *a, **k): ...
        def put_asset(self, pid, name, data, replace=False):
            pushed[name] = len(data)
            return {"src": f"/base/assets/{name}", "path": f"public/assets/{name}"}

    monkeypatch.setattr("sparrow.workshop.client.Workshop", WS)
    msg, done = agent_build.followup_message(run, {"nav-logo": "upload"}, {})
    assert done == ["nav-logo"]
    assert pushed and next(iter(pushed)).startswith("owner-")
    assert "logo" in msg and "/base/assets/owner-" in msg

    agent_build.mark_followups(run, done)
    left = steps.load_followups(run)
    assert left["answered"] is True
    assert all(o.get("asset_id") != "nav-logo" for o in left["options"])


# ── the source cache ────────────────────────────────────────────────────────

@dataclass
class _Band:
    index: int
    shot: str = ""


@dataclass
class _Reg:
    frame: str = ""


@dataclass
class _Extract:
    url: str
    ok: bool = True
    bands: list = field(default_factory=list)
    register: _Reg | None = None


def test_a_cached_read_comes_back_rooted_in_the_new_project(tmp_path, monkeypatch):
    monkeypatch.setattr(source_cache, "ROOT", tmp_path / "cache")
    first, second = tmp_path / "p1" / "sources", tmp_path / "p2" / "sources"
    first.mkdir(parents=True)
    bands = []
    for i in range(4):
        f = first / f"site_com-b{i:02d}.png"
        f.write_bytes(png())
        bands.append(_Band(i, str(f)))
    reg = _Reg(frame=str(first / "site_com-v00.png"))
    (first / "site_com-v00.png").write_bytes(png())
    reg._bands = bands                       # hung on after construction, as SOURCES does
    source_cache.save("https://site.com/", first, _Extract("https://site.com/", True, bands, reg))

    got = source_cache.load("https://site.com", second)
    assert got is not None
    assert all(b.shot.startswith(str(second)) and (second / b.shot.split("/")[-1]).is_file()
               for b in got.bands)
    assert got.register.frame.startswith(str(second))
    assert got.register._bands[0].shot.startswith(str(second))


def test_an_incomplete_read_is_not_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(source_cache, "ROOT", tmp_path / "cache")
    out = tmp_path / "p1"
    out.mkdir()
    source_cache.save("https://thin.com", out, _Extract("https://thin.com", True, [_Band(0)]))
    source_cache.save("https://wall.com", out, _Extract("https://wall.com", False, [_Band(i) for i in range(5)]))
    assert source_cache.load("https://thin.com", tmp_path / "p2") is None
    assert source_cache.load("https://wall.com", tmp_path / "p2") is None


def test_the_cache_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setattr(source_cache, "ROOT", tmp_path / "cache")
    monkeypatch.setenv("SPARROW_SOURCE_CACHE", "0")
    out = tmp_path / "p1"
    out.mkdir()
    source_cache.save("https://site.com", out, _Extract("https://site.com", True, [_Band(i) for i in range(4)]))
    assert not (tmp_path / "cache").exists()


# ── motion, without COMPOSE ─────────────────────────────────────────────────

def _measured(run, vids, sites_read=3):
    (run.dir / steps.MOTION).write_text(json.dumps(vids))
    (run.dir / "sources").mkdir(exist_ok=True)
    (run.dir / "sources" / "palettes.json").write_text(
        json.dumps({f"s{i}.com": {} for i in range(sites_read)}))


def _movers(run):
    return [(s.id, s.motion_prominence) for s in steps._bb(run).sections if s.carries_motion]


def test_no_measured_video_plans_no_video(tmp_path):
    run = fast_project(tmp_path, {"hero": ["a product shot"]})
    drain(steps.step_asset_gate(run))
    assert _movers(run) == []
    assert all(a["kind"] != "video" for a in steps.load_plan(run))


def test_footage_under_a_headline_puts_video_under_the_hero(tmp_path):
    run = fast_project(tmp_path, {"hero": ["a product shot"],
                                  "feature-grid": ["a product shot"]})
    _measured(run, [
        {"site": "s0.com", "w": 1440, "h": 700, "bleed": True, "under_heading": True},
        {"site": "s1.com", "w": 800, "h": 600},
    ])
    drain(steps.step_asset_gate(run))
    assert _movers(run) == [("hero", "dominant")]
    video = [a for a in steps.load_plan(run) if a["kind"] == "video"]
    assert [v["section_id"] for v in video] == ["hero"]
    assert video[0]["decision"] == "generate"


def test_video_on_a_minority_of_sources_is_not_planned(tmp_path):
    run = fast_project(tmp_path, {"hero": ["a product shot"]})
    _measured(run, [{"site": "s0.com", "w": 1440, "h": 700, "under_heading": True}])
    drain(steps.step_asset_gate(run))
    assert _movers(run) == []


def test_an_animated_icon_is_not_footage(tmp_path):
    run = fast_project(tmp_path, {"hero": ["a product shot"]})
    _measured(run, [{"site": "s0.com", "w": 22, "h": 24},
                    {"site": "s1.com", "w": 24, "h": 24}])
    drain(steps.step_asset_gate(run))
    assert _movers(run) == []


def test_photos_sent_with_the_prompt_do_not_switch_off_video(tmp_path):
    run = fast_project(tmp_path, {"hero": ["a product shot"],
                                  "feature-grid": ["a product shot"]})
    steps.add_owner_image(run, "room.jpg", png(), "the dining room at lunch")
    _measured(run, [
        {"site": "s0.com", "w": 1440, "h": 700, "bleed": True, "under_heading": True},
        {"site": "s1.com", "w": 800, "h": 600},
    ])
    drain(steps.step_asset_gate(run))
    assert _movers(run) == [("hero", "dominant")]
    plan = {a["id"]: a for a in steps.load_plan(run)}
    assert plan["owner-1"]["decision"] == "upload", "the owner's photo is used"


def test_with_the_owners_photos_an_empty_slot_is_not_generated(tmp_path):
    run = fast_project(tmp_path, {"nav": ["the company wordmark"],
                                  "hero": ["a photograph of a dish"]})
    steps.add_owner_image(run, "dish.jpg", png(), "our signature dish")
    drain(steps.step_asset_gate(run))
    plan = {a["id"]: a["decision"] for a in steps.load_plan(run)}
    assert plan["hero-1"] == "skip", "the agent fills it from the owner's photos"
    assert plan["owner-1"] == "upload"
    assert plan["nav-logo"] == "wordmark"
    asked = {o.get("asset_id"): o["used"] for o in steps.load_followups(run)["options"]}
    assert asked["hero-1"] == "skip", "still asked afterwards, with what was used"


def test_a_published_photo_keeps_as_is_through_the_fast_gate(tmp_path):
    run = fast_project(tmp_path, {"hero": ["a photograph of a dish"]})
    steps.add_owner_image(run, "room.jpg", png(), "the dining room", as_is=True)
    drain(steps.step_asset_gate(run))
    plan = {a["id"]: a["decision"] for a in steps.load_plan(run)}
    assert plan["owner-1"] == "as_is", "never scrubbed or restyled"


def test_without_owner_photos_slots_are_still_generated():
    assert steps.fast_decision({"id": "h", "kind": "image", "upload": None}) == "generate"
    assert steps.fast_decision({"id": "h", "kind": "image", "upload": None}, owned=True) == "skip"


def test_a_cut_out_photo_keeps_its_transparency(tmp_path):
    from PIL import Image
    import io
    im = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
    im.paste((200, 120, 60, 255), (10, 10, 30, 30))
    buf = io.BytesIO(); im.save(buf, "PNG")
    out = tmp_path / "o.png"
    steps._write_png(buf.getvalue(), out, Image)
    with Image.open(out) as got:
        assert got.mode == "RGBA" and got.getpixel((1, 1))[3] == 0, "not painted black"
    buf = io.BytesIO(); Image.new("RGB", (8, 8), (9, 9, 9)).save(buf, "JPEG")
    steps._write_png(buf.getvalue(), out, Image)
    with Image.open(out) as got:
        assert got.mode == "RGB"
