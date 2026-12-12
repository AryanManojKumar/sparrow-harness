"""The backup route: a stalled or failing primary is answered by the backup,
and while the primary is known bad the backup goes first."""

import time

import pytest

from sparrow import providers as p


@pytest.fixture(autouse=True)
def fresh_hold():
    p._backup["until"] = 0.0
    yield
    p._backup["until"] = 0.0


def boom():
    raise RuntimeError("500 from azure")


def test_a_healthy_primary_never_touches_the_backup():
    calls = []
    r, route = p.with_backup(lambda: "azure", lambda: calls.append(1) or "eleven", after=5)
    assert (r, route, calls) == ("azure", "primary", [])
    assert p._backup["until"] == 0.0


def test_a_failing_primary_is_answered_by_the_backup_and_holds_it():
    r, route = p.with_backup(boom, lambda: "eleven", after=5)
    assert (r, route) == ("eleven", "backup")
    assert p._backup["until"] > time.time()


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


def test_a_failing_backup_during_the_hold_falls_back_to_the_primary():
    p._backup["until"] = time.time() + 60
    r, route = p.with_backup(lambda: "azure", boom, after=5)
    assert (r, route) == ("azure", "primary")


def test_both_failing_raises():
    with pytest.raises(RuntimeError):
        p.with_backup(boom, boom, after=5)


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
