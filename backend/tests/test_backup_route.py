"""The backup route: text-only calls switch to the backup when Azure fails,
refuses or stalls; calls with pictures never leave Azure; a failed backup
rests instead of hanging every call after it."""

import time

import httpx
import openai
import pytest

from sparrow import gateway as g
from sparrow import providers as p


@pytest.fixture(autouse=True)
def fresh_state():
    p._backup.update(until=0.0, rest=0.0)
    g._state.update(azure_bad_until=0.0, backup_bad_until=0.0)
    yield
    p._backup.update(until=0.0, rest=0.0)
    g._state.update(azure_bad_until=0.0, backup_bad_until=0.0)


def status_error(code: int) -> openai.APIStatusError:
    req = httpx.Request("POST", "https://azure.example/chat/completions")
    return openai.APIStatusError(f"HTTP {code}", response=httpx.Response(code, request=req),
                                 body=None)


def boom():
    raise ConnectionError("azure went away")


# ── pipeline (providers.with_backup) ─────────────────────────────────────────

def test_a_healthy_primary_never_touches_the_backup():
    calls = []
    r, route = p.with_backup(lambda: "azure", lambda: calls.append(1) or "eleven", after=5)
    assert (r, route, calls) == ("azure", "primary", [])
    assert p._backup["until"] == 0.0


def test_a_failing_primary_is_answered_by_the_backup_and_holds_it():
    r, route = p.with_backup(boom, lambda: "eleven", after=5)
    assert (r, route) == ("eleven", "backup")
    assert p._backup["until"] > time.time()


@pytest.mark.parametrize("code", [500, 502, 429, 403, 401])
def test_errors_and_refusals_switch(code):
    def refused():
        raise status_error(code)
    assert p.with_backup(refused, lambda: "eleven", after=5) == ("eleven", "backup")


@pytest.mark.parametrize("exc", [status_error(400), status_error(404), ValueError("bad json")])
def test_a_bad_request_is_not_sent_elsewhere(exc):
    called = []

    def bad():
        raise exc
    with pytest.raises(type(exc)):
        p.with_backup(bad, lambda: called.append(1) or "eleven", after=5)
    assert called == []


def test_a_silent_primary_is_raced_by_the_backup():
    t = time.time()
    r, route = p.with_backup(lambda: time.sleep(3) or "azure", lambda: "eleven", after=0.2)
    assert (r, route) == ("eleven", "backup")
    assert time.time() - t < 2


def test_during_the_hold_the_backup_goes_first():
    p._backup["until"] = time.time() + 60
    calls = []
    r, route = p.with_backup(lambda: calls.append("azure") or "azure", lambda: "eleven", after=5)
    assert (r, route, calls) == ("eleven", "backup", [])


def test_a_failing_backup_falls_back_to_the_primary_and_rests():
    p._backup["until"] = time.time() + 60
    r, route = p.with_backup(lambda: "azure", boom, after=5)
    assert (r, route) == ("azure", "primary")
    assert p._backup["rest"] > time.time()


def test_a_resting_backup_is_not_offered(monkeypatch):
    monkeypatch.setenv("elevenlabs", "k")
    p._backup["rest"] = time.time() + 60
    assert p.backup_client() is None


def test_both_failing_raises():
    with pytest.raises(ConnectionError):
        p.with_backup(boom, boom, after=5)


def test_backup_calls_cost_no_azure_dollars():
    c = p.Completion("x", "backup:gpt-6.1-terra", 100_000, 10_000)
    assert c.cost("azure", p.Tier.MID) == 0.0
    assert p.Completion("x", "gpt-6.1-terra", 100_000, 10_000).cost("azure", p.Tier.MID) > 0


def test_calls_with_images_never_go_to_the_blind_backup(monkeypatch):
    """The hosted adapter runs with images off; a vision step must not get a
    confident answer from a model that could not see."""
    used = []
    monkeypatch.setattr(p, "backup_client", lambda: used.append(1) or object())

    class Fake:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    from types import SimpleNamespace as N
                    return N(usage=None, choices=[N(message=N(content="ok"))])

    prov = object.__new__(p.AzureAPIMProvider)
    prov.client = Fake
    small_png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
    c = prov.complete(tier=p.Tier.MID, system="s", user="u", max_tokens=10, images=[small_png])
    assert c.text == "ok" and used == []


# ── build agent (gateway.plan_routes) ────────────────────────────────────────

TEXT = {"messages": [{"role": "user", "content": "build the site"}]}
PICTURE = {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "look"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]}


def test_text_calls_try_azure_then_the_backup():
    assert [r for r, _ in g.plan_routes(TEXT, True)] == ["azure", "backup"]


def test_picture_calls_stay_on_azure_with_no_time_cut():
    """Planning and page-writing calls carry the references; those are the
    calls Azure stalls on, and the ones a blind model would build worst."""
    assert g.plan_routes(PICTURE, True) == [("azure", None)]


def test_after_azure_fails_text_calls_go_to_the_backup_first():
    g._state["azure_bad_until"] = time.time() + 60
    assert [r for r, _ in g.plan_routes(TEXT, True)] == ["backup", "azure"]
    assert g.plan_routes(PICTURE, True) == [("azure", None)]


def test_a_resting_backup_is_skipped():
    g._state["backup_bad_until"] = time.time() + 60
    assert g.plan_routes(TEXT, True) == [("azure", None)]


def test_no_backup_means_azure_only():
    assert g.plan_routes(TEXT, False) == [("azure", None)]


@pytest.mark.parametrize("code,expected", [(500, True), (502, True), (429, True), (403, True),
                                           (401, True), (400, False), (404, False), (413, False)])
def test_which_answers_switch(code, expected):
    assert g.switches(code) is expected
