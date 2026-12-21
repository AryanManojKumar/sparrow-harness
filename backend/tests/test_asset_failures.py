"""One image that cannot be made costs that image, not the other ten.

Measured on a real run (Mist & Mulberry): eleven images queued four at a time;
after the third, Azure answered one call with an empty completion, the error
escaped the loop, and the eight still to come were never collected. The page
shipped with flat placeholders in seven slots. And a brand check that could not
RUN took down an image that had already been made and paid for.
"""
from __future__ import annotations

from sparrow import steps
from sparrow.blackboard.schema import Blackboard, Provenance

from test_asset_gate import StubCurator, decided, drain


class _Flaky(StubCurator):
    """Fails to generate the briefs in `fail`, and/or fails to read images back."""

    fail: set[str] = set()
    branding_breaks = False

    def generate(self, brief, _ds, **kw):
        if brief in self.fail:
            raise RuntimeError("Azure returned an empty completion.")
        return super().generate(brief, _ds, **kw)

    def check_branding(self, image, product_name):
        if self.branding_breaks:
            raise RuntimeError("Azure returned an empty completion.")
        return super().check_branding(image, product_name)


def _run(run, monkeypatch, fail=(), branding_breaks=False):
    import sparrow.agents.curator as curator_mod
    _Flaky.fail, _Flaky.branding_breaks = set(fail), branding_breaks
    monkeypatch.setattr(curator_mod, "Curator", lambda: _Flaky())
    (run.dir / steps.PENDING_ASSETS).write_text("{}")         # as the agent build leaves it
    events, _ = drain(steps.step_assets(run))
    bb = Blackboard.model_validate_json(run.blackboard_path.read_text())
    return events, bb


BRIEFS = {"hero": ["hero shot"], "feature-grid": ["walk", "meal", "veranda"]}
ALL = {"hero-1": "generate", "feature-grid-1": "generate",
       "feature-grid-2": "generate", "feature-grid-3": "generate"}


def test_one_failed_generation_does_not_stop_the_others(tmp_path, monkeypatch):
    run = decided(tmp_path, BRIEFS, ALL)
    events, bb = _run(run, monkeypatch, fail={"meal"})
    assert sorted(a.id for a in bb.assets) == ["feature-grid-1", "feature-grid-3", "hero-1"]
    assert any("feature-grid-2: could not be made" in e.message for e in events)
    assert any("1 of 4 generation(s) failed" in e.message for e in events)


def test_the_stage_stays_unfinished_so_the_next_run_retries_only_the_failed(tmp_path,
                                                                            monkeypatch):
    run = decided(tmp_path, BRIEFS, ALL)
    _run(run, monkeypatch, fail={"meal"})
    assert (run.dir / steps.PENDING_ASSETS).exists(), "the marker must survive a failure"
    assert steps.pending_assets(run) == {"feature-grid-2"}, \
        "it names only what failed — the follow-ups offer to retry exactly these"

    _events, bb = _run(run, monkeypatch)                       # the provider recovered
    assert _Flaky.fail == set()
    regenerated = StubCurator.last.generated
    assert regenerated == ["meal"], f"only the missing one is made again, not {regenerated}"
    assert len(bb.assets) == 4
    assert not (run.dir / steps.PENDING_ASSETS).exists()


def test_a_brand_check_that_cannot_run_keeps_the_image(tmp_path, monkeypatch):
    run = decided(tmp_path, {"hero": ["hero shot"]}, {"hero-1": "generate"})
    events, bb = _run(run, monkeypatch, branding_breaks=True)
    assert [a.provenance for a in bb.assets] == [Provenance.GENERATED]
    assert bb.assets[0].rejected == ["branding not checked — RuntimeError"]
    assert any("did not run" in e.message for e in events)
    assert not (run.dir / steps.PENDING_ASSETS).exists(), "nothing is missing"
